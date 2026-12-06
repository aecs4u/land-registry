"""
API Router for Land Registry Application
Centralizes all API endpoints for better organization and maintainability
"""

import asyncio
import boto3
from botocore import UNSIGNED
from botocore.config import Config
from fastapi import APIRouter, Body, UploadFile, File, HTTPException, Depends, Query, Path as ApiPath, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.security import HTTPBearer
import geopandas as gpd
from io import BytesIO
import json
import logging
import math
import os
import pandas as pd
from pathlib import Path
from datetime import datetime, timedelta, timezone
from pydantic import BaseModel, ConfigDict, ValidationError
import tempfile
import time
from typing import Dict, Any, List, Literal, Optional
import hashlib
import sqlite3
from uuid import UUID
import httpx

from land_registry.shared_state import STATE
from land_registry.map import (
    extract_qpkg_data, find_adjacent_polygons_by_geometry,
    get_current_gdf, set_current_gdf, set_current_layers, get_current_layers
)
from land_registry.s3_storage import get_s3_storage, S3Settings, configure_s3_storage
from land_registry.file_availability_db import file_availability_db
from land_registry.config import (
    s3_settings, cadastral_settings, get_cadastral_data_root, db_settings as app_db_settings
)
from land_registry.database import get_async_db
from land_registry.spatialite import load_layer as load_spatialite_layer
from land_registry.models import (
    CadastralLookupItem,
    CadastralLookupResponse,
    CadastralCacheInfoResponse,
    ComuniSearchResponse,
    ErrorResponse,
    GeoJSONFeatureCollection,
    SavedParcelCollectionResponse,
    SavedParcelCreateRequest,
    SavedParcelUpdateRequest,
    SavedParcelResponse,
    UserPreferences,
)
from land_registry.parcel_identity import (
    build_source_key,
    canonical_source_key,
    parcel_identity_id,
    parcel_version_id,
)
from land_registry.parcel_feature_gates import PARCEL_ALERTS_ENABLED
from land_registry.cadastral_db import CadastralDatabase, CadastralFilter
from land_registry.dependencies import _cadastral_registry, _datashader_registry, _discover_ple_databases, empty_datashader_tile
from land_registry.pvp_sales import CATEGORY_KEYS as PVP_CATEGORY_KEYS, PERIODS as PVP_PERIODS, get_pvp_sales_store
from land_registry.tile_cache import map_tile_cache
from land_registry.map_layers import (
    get_map_layer,
    get_map_layer_source,
    get_map_search_source,
    geojson_zoom_required,
    map_layer_catalog,
    ensure_map_search_source_warm,
)
from land_registry.map_observability import map_metrics
from land_registry.parcel_search import parse_cadastral_components
from land_registry.parcel_flag_refresh import (
    get_parcel_flag_refresh,
    start_parcel_flag_refresh,
)
from land_registry import stats_service
# Import proper JWT verification from aecs4u-auth
from land_registry.routers.auth import (
    get_current_user,
    get_current_user_optional,
    get_current_superuser,
    ClerkUser,
)

# Configure logger
logger = logging.getLogger(__name__)


def _json_safe(value: Any) -> Any:
    """Convert scalar values from GeoPandas/NumPy into JSON primitives.

    Spatial lookups commonly return ``numpy`` scalar values from a GeoDataFrame.
    Starlette's encoder cannot serialize those values, which previously turned a
    successful cadastral identify into a 500 response.
    """
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return _json_safe(item())
        except (TypeError, ValueError):
            pass
    return value


def _geojson_lineage(source: str, dataset: str, method: Optional[str] = None) -> Dict[str, Any]:
    """Return conservative lineage metadata for an EPSG:4326 GeoJSON response.

    Version and source CRS are intentionally omitted when the current backend
    cannot prove them. This keeps the contract explicit without inventing
    provenance values for legacy/local datasets.
    """
    return {
        "source": source,
        "dataset": dataset,
        "output_crs": "EPSG:4326",
        "units": {},
        "method": method,
    }


# ============================================================================
# Pydantic Models
# ============================================================================

from pydantic import Field, field_validator
import re


class PolygonSelection(BaseModel):
    feature_id: int = Field(..., ge=0, description="Feature ID must be non-negative")
    geometry: Dict[str, Any] = Field(..., description="GeoJSON geometry object")
    touch_method: str = Field(default="touches", pattern="^(touches|intersects|overlaps)$")

    @field_validator('geometry')
    @classmethod
    def validate_geometry(cls, v):
        if 'type' not in v:
            raise ValueError('GeoJSON geometry must have a "type" field')
        if v.get('type') not in ['Point', 'LineString', 'Polygon', 'MultiPoint', 'MultiLineString', 'MultiPolygon']:
            raise ValueError(f'Invalid GeoJSON geometry type: {v.get("type")}')
        return v


class CadastralFileRequest(BaseModel):
    file_paths: List[str] = Field(..., min_length=1, max_length=500, description="List of file paths to load")
    clear_existing: bool = Field(default=True, description="Clear existing layers before loading")
    # At high zoom the municipality PLE file can contain hundreds of
    # thousands of parcels. The map sends its current viewport so the server
    # can keep the response interactive while retaining full-file loading for
    # batch/low-zoom requests.
    bbox: Optional[List[float]] = Field(default=None, min_length=4, max_length=4)

    @field_validator('file_paths')
    @classmethod
    def validate_files(cls, v):
        # Validate file paths don't contain path traversal attempts
        for path in v:
            if '..' in path or path.startswith('/'):
                raise ValueError(f'Invalid file path: {path}')
            # Validate extension
            if not any(path.lower().endswith(ext) for ext in ['.gpkg', '.fgb', '.geojson', '.shp', '.kml', '.qpkg']):
                raise ValueError(f'Unsupported file format: {path}')
        return v

    @field_validator('bbox')
    @classmethod
    def validate_bbox(cls, v):
        if v is None:
            return v
        west, south, east, north = v
        if west >= east or south >= north:
            raise ValueError('bbox must be [west, south, east, north] with increasing bounds')
        if not (-180 <= west <= 180 and -180 <= east <= 180 and -90 <= south <= 90 and -90 <= north <= 90):
            raise ValueError('bbox coordinates are outside WGS84 bounds')
        return v


class S3ConfigRequest(BaseModel):
    bucket_name: str = Field(default="catasto-2025", min_length=3, max_length=63)
    region: str = Field(default="eu-central-1", pattern="^[a-z]{2}-[a-z]+-[0-9]+$")
    endpoint_url: Optional[str] = None
    access_key_id: Optional[str] = Field(default=None, min_length=16, max_length=128)
    secret_access_key: Optional[str] = Field(default=None, min_length=16, max_length=128)


class DrawnPolygonsRequest(BaseModel):
    geojson: Dict[str, Any] = Field(..., description="GeoJSON FeatureCollection")
    filename: str = Field(default="drawn_polygons.json", max_length=255)

    @field_validator('filename')
    @classmethod
    def validate_filename(cls, v):
        # Prevent path traversal and ensure valid filename
        if '..' in v or '/' in v or '\\' in v:
            raise ValueError('Filename cannot contain path separators')
        if not v.endswith('.json') and not v.endswith('.geojson'):
            raise ValueError('Filename must end with .json or .geojson')
        # Validate filename characters
        if not re.match(r'^[\w\-. ]+$', v):
            raise ValueError('Filename contains invalid characters')
        return v

    @field_validator('geojson')
    @classmethod
    def validate_geojson(cls, v):
        if v.get('type') != 'FeatureCollection':
            raise ValueError('GeoJSON must be a FeatureCollection')
        if 'features' not in v:
            raise ValueError('GeoJSON FeatureCollection must have "features" array')
        return v


class PublicGeoDataRequest(BaseModel):
    s3_key: str = Field(..., min_length=1, max_length=1024, description="S3 key path")
    layer: int = Field(default=0, ge=0, le=100, description="Layer index for GPKG files")

    @field_validator('s3_key')
    @classmethod
    def validate_s3_key(cls, v):
        # Prevent path traversal
        if '..' in v:
            raise ValueError('S3 key cannot contain path traversal')
        # Validate extension
        if not any(v.lower().endswith(ext) for ext in ['.gpkg', '.fgb', '.geojson', '.shp', '.kml']):
            raise ValueError(f'Unsupported file format in S3 key: {v}')
        return v


class ControlStateUpdate(BaseModel):
    control_id: str = Field(..., min_length=1, max_length=50, pattern="^[a-zA-Z0-9_-]+$")
    enabled: bool


class FilterBody(BaseModel):
    region: Optional[str] = Field(default=None, max_length=100)
    province: Optional[str] = Field(default=None, max_length=10)


class SpatialiteQueryRequest(BaseModel):
    """Request model for loading SpatiaLite data."""

    table: Optional[str] = Field(default=None, max_length=128)
    conditions: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Column=value pairs for filtering, e.g. {\"CODSEZ\": \"ABRUZZO\"}. "
                    "Column names must be plain identifiers (letters/digits/underscores).",
    )
    limit: Optional[int] = Field(default=None, ge=1, le=10000)
    layer_type: Optional[str] = Field(default="map", pattern="^(map|ple)$", description="map=fogli, ple=particelle")


class CadastralQueryRequest(BaseModel):
    """Exhaustive filter for cadastral polygon queries."""

    # Geographic hierarchy
    regione: Optional[str] = Field(default=None, max_length=50, description="Region name (e.g., LOMBARDIA)")
    provincia: Optional[str] = Field(default=None, max_length=10, description="Province code (e.g., MI)")
    comune: Optional[str] = Field(default=None, max_length=10, description="Municipality code (e.g., I056)")
    comune_name: Optional[str] = Field(default=None, max_length=100, description="Municipality name search")

    # Cadastral hierarchy
    foglio: Optional[int] = Field(default=None, ge=1, description="Single foglio number")
    foglio_list: Optional[List[int]] = Field(default=None, max_length=100, description="List of fogli")
    particella: Optional[int] = Field(default=None, ge=1, description="Single particella number")
    particella_list: Optional[List[int]] = Field(default=None, max_length=1000, description="List of particelle")
    particella_min: Optional[int] = Field(default=None, ge=1, description="Particella range minimum")
    particella_max: Optional[int] = Field(default=None, ge=1, description="Particella range maximum")

    # Spatial filters
    bbox_min_lon: Optional[float] = Field(default=None, ge=-180, le=180)
    bbox_min_lat: Optional[float] = Field(default=None, ge=-90, le=90)
    bbox_max_lon: Optional[float] = Field(default=None, ge=-180, le=180)
    bbox_max_lat: Optional[float] = Field(default=None, ge=-90, le=90)
    point_lon: Optional[float] = Field(default=None, ge=-180, le=180, description="Find parcels at point")
    point_lat: Optional[float] = Field(default=None, ge=-90, le=90)

    # Temporal filters
    date_from: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD")
    date_to: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="YYYY-MM-DD")

    # Data type
    layer_type: Optional[str] = Field(default=None, pattern="^(map|ple)$", description="map=fogli, ple=particelle")

    # Pagination
    limit: Optional[int] = Field(default=1000, ge=1, le=10000)
    offset: int = Field(default=0, ge=0)

    def to_cadastral_filter(self) -> CadastralFilter:
        """Convert to CadastralFilter object."""
        from datetime import datetime

        # Build bbox tuple if all coordinates provided
        bbox = None
        if all(v is not None for v in [self.bbox_min_lon, self.bbox_min_lat, self.bbox_max_lon, self.bbox_max_lat]):
            bbox = (self.bbox_min_lon, self.bbox_min_lat, self.bbox_max_lon, self.bbox_max_lat)

        # Build point tuple if both coordinates provided
        point = None
        if self.point_lon is not None and self.point_lat is not None:
            point = (self.point_lon, self.point_lat)

        # Build particella range if both provided
        particella_range = None
        if self.particella_min is not None and self.particella_max is not None:
            particella_range = (self.particella_min, self.particella_max)

        # Parse dates
        date_from = None
        date_to = None
        if self.date_from:
            date_from = datetime.strptime(self.date_from, "%Y-%m-%d")
        if self.date_to:
            date_to = datetime.strptime(self.date_to, "%Y-%m-%d")

        return CadastralFilter(
            regione=self.regione,
            provincia=self.provincia,
            comune=self.comune,
            comune_name=self.comune_name,
            foglio=self.foglio,
            foglio_list=self.foglio_list,
            particella=self.particella,
            particella_list=self.particella_list,
            particella_range=particella_range,
            bbox=bbox,
            point=point,
            date_from=date_from,
            date_to=date_to,
            layer_type=self.layer_type,
            limit=self.limit,
            offset=self.offset,
        )


class PointLookupRequest(BaseModel):
    """Request for point-in-cadastral lookup."""

    model_config = ConfigDict(strict=True, extra="forbid")

    lon: float = Field(..., ge=-180, le=180, description="Longitude (WGS84)")
    lat: float = Field(..., ge=-90, le=90, description="Latitude (WGS84)")
    regione: Optional[str] = Field(default=None, max_length=50)
    provincia: Optional[str] = Field(default=None, max_length=10)
    comune: Optional[str] = Field(default=None, max_length=10)
    layer_type: Optional[str] = Field(default=None, pattern="^(map|ple)$", description="map=fogli, ple=particelle")
    limit: int = Field(default=200, ge=1, le=5000)


class ZoneOverlayLookupRequest(BaseModel):
    """Request for cadastral lookup using a zone geometry."""

    model_config = ConfigDict(strict=True, extra="forbid")

    zone_geojson: Dict[str, Any] = Field(..., description="GeoJSON Feature geometry used as overlay")
    relation: Literal["within", "intersects"] = Field(default="intersects")
    regione: Optional[str] = Field(default=None, max_length=50)
    provincia: Optional[str] = Field(default=None, max_length=10)
    comune: Optional[str] = Field(default=None, max_length=10)
    layer_type: Optional[str] = Field(default=None, pattern="^(map|ple)$", description="map=fogli, ple=particelle")
    limit: int = Field(default=2000, ge=1, le=20000)

    @field_validator("zone_geojson")
    @classmethod
    def validate_zone_geojson(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        if value.get("type") != "Feature":
            raise ValueError("zone_geojson must be a GeoJSON Feature")
        geometry = value.get("geometry")
        if not isinstance(geometry, dict):
            raise ValueError("zone_geojson must contain a geometry object")
        if geometry.get("type") not in {"Polygon", "MultiPolygon"}:
            raise ValueError("zone_geojson geometry must be Polygon or MultiPolygon")
        return value


class SisterBatchSelectionRequest(BaseModel):
    """Selected canonical parcels or a drawn Polygon for SISTER batch export."""

    parcel_ids: Optional[List[int]] = Field(default=None, max_length=5000)
    geometry: Optional[Dict[str, Any]] = None

    @field_validator("geometry")
    @classmethod
    def validate_sister_batch_geometry(cls, value):
        if value is None:
            return value
        if value.get("type") != "Polygon":
            raise ValueError("geometry must be a GeoJSON Polygon")
        coordinates = value.get("coordinates")
        if not isinstance(coordinates, list) or len(coordinates) != 1:
            raise ValueError("geometry must have one exterior ring and no holes")
        ring = coordinates[0]
        if not isinstance(ring, list) or not 4 <= len(ring) <= 257 or ring[0] != ring[-1]:
            raise ValueError("polygon ring must be closed and have 3 to 256 vertices")
        for point in ring:
            if (
                not isinstance(point, (list, tuple))
                or len(point) != 2
                or any(isinstance(value, bool) or not isinstance(value, (int, float)) for value in point)
            ):
                raise ValueError("polygon coordinates must be longitude/latitude pairs")
            longitude, latitude = point
            if not 6.4 <= longitude <= 18.7 or not 36.2 <= latitude <= 47.3:
                raise ValueError("polygon must be inside the cadastral map coverage bounds")
        return value


# ============================================================================
# API Router Setup
# ============================================================================

api_router = APIRouter()
_MAP_SEARCH_CACHE_TTL = 5 * 60
_map_search_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}


def _stale_map_search(query: str, limit: int, response: Response) -> dict[str, Any] | None:
    cached = _map_search_cache.get((query.casefold(), limit))
    if cached is None or time.monotonic() - cached[0] > _MAP_SEARCH_CACHE_TTL:
        return None
    response.headers["X-Data-Stale"] = "true"
    response.headers["Warning"] = '110 - "Response is stale during a map-search outage"'
    return cached[1]

# Authentication utilities
security = HTTPBearer()


SALES_BBOX_DEFAULT_LIMIT = 20000
# How long one request waits for the shared national snapshot to finish loading
# (a cold start reads ~700k rows). Past this the client gets 503 + Retry-After
# and polls, instead of holding a connection open for minutes.
SALES_LOAD_WAIT_SECONDS = float(os.getenv("MAP_SALES_LOAD_WAIT_SECONDS", "12"))


def _parse_sales_bbox(value: Optional[str]) -> Optional[tuple[float, float, float, float]]:
    """Parse ``west,south,east,north``; reject malformed or inverted boxes."""
    if value is None or not value.strip():
        return None
    try:
        west, south, east, north = (float(part) for part in value.split(","))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="bbox must be west,south,east,north") from exc
    if not all(math.isfinite(v) for v in (west, south, east, north)):
        raise HTTPException(status_code=400, detail="bbox must be finite numbers")
    if not (-180 <= west <= east <= 180 and -90 <= south <= north <= 90):
        raise HTTPException(status_code=400, detail="bbox is out of range or inverted")
    return west, south, east, north


async def get_sales_map_points(
    period: str = "upcoming",
    category: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    refresh: bool = False,
    bbox: Optional[tuple[float, float, float, float]] = None,
    limit: Optional[int] = None,
):
    """Geocoded public-auction sales (PVP) from the enriched map-view cache.

    ``bbox`` (west, south, east, north) restricts the response to the points in
    the viewport, capped at ``limit``; without it the national feed is returned.

    ``category`` is a comma-separated list of category keys. The first request
    waits for the shared startup snapshot load, so the map progress indicator
    stays active rather than treating a normal cold load as unavailable data.
    """
    if period not in PVP_PERIODS:
        raise HTTPException(status_code=400, detail=f"period must be one of: {', '.join(PVP_PERIODS)}")
    categories = {item.strip() for item in category.split(",") if item.strip()} if category else None
    unknown = sorted((categories or set()) - set(PVP_CATEGORY_KEYS))
    if unknown:
        raise HTTPException(status_code=400, detail=f"unknown category: {', '.join(unknown)}")
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=400, detail="min_price must not exceed max_price")
    try:
        payload = await asyncio.wait_for(
            get_pvp_sales_store().map_points(
                period=period, categories=categories, min_price=min_price, max_price=max_price,
                wait=True, refresh=refresh, bbox=bbox, limit=limit,
            ),
            timeout=SALES_LOAD_WAIT_SECONDS,
        )
    except asyncio.TimeoutError:
        # The load keeps running in the store's shielded task; the next poll
        # finds it finished.
        raise HTTPException(
            status_code=503, detail="Sales data is loading",
            headers={"Retry-After": "10", "Cache-Control": "no-store"},
        )
    except Exception as exc:
        logger.warning("PVP sales map points failed: %s", exc)
        raise HTTPException(
            status_code=503, detail="Sales data unavailable",
            headers={"Retry-After": "30", "Cache-Control": "no-store"},
        ) from exc
    if payload is None:
        raise HTTPException(
            status_code=503, detail="Sales data is loading",
            headers={"Retry-After": "10", "Cache-Control": "no-store"},
        )
    return payload


@api_router.get("/sales/map-points")
async def sales_map_points(
    request: Request,
    period: str = Query("upcoming"),
    category: Optional[str] = Query(None),
    min_price: Optional[float] = Query(None, ge=0),
    max_price: Optional[float] = Query(None, ge=0),
    refresh: bool = Query(False),
    bbox: Optional[str] = Query(None, description="west,south,east,north (WGS84): only points inside the viewport"),
    limit: Optional[int] = Query(None, ge=1, le=60000, description="maximum points returned with bbox (default 20000)"),
):
    """Serve sales from the PVP view when the stats database is configured.

    Pass ``bbox`` so the response holds only what the map can show; without it
    the whole national feed is returned for existing consumers. Without the
    stats database the request goes to the external sales service, as before.
    """
    if get_pvp_sales_store().available:
        parsed_bbox = _parse_sales_bbox(bbox)
        if parsed_bbox is not None and limit is None:
            limit = SALES_BBOX_DEFAULT_LIMIT
        return await get_sales_map_points(period, category, min_price, max_price, refresh, parsed_bbox, limit)
    return await proxy_sales_map_points(request)


@api_router.get("/sales/nearby-points")
async def sales_nearby_points(
    lat: float = Query(..., ge=-90, le=90),
    lng: float = Query(..., ge=-180, le=180),
    radius_km: float = Query(10, gt=0, le=50),
    limit: int = Query(8, ge=1, le=50),
):
    """Return a compact nearby PVP result instead of sending the national map feed."""
    store = get_pvp_sales_store()
    if not store.available:
        raise HTTPException(status_code=503, detail="Nearby sales data unavailable")
    try:
        # The first request starts the shared snapshot refresh but does not
        # make a parcel-panel section wait for a national-scale cold load.
        # Once ready, subsequent nearby requests use the cached snapshot.
        payload = await store.nearby_points(lat=lat, lng=lng, radius_km=radius_km, limit=limit, wait=False)
    except Exception as exc:
        logger.warning("Nearby PVP sales lookup failed: %s", exc)
        raise HTTPException(
            status_code=503, detail="Nearby sales data unavailable",
            headers={"Retry-After": "30", "Cache-Control": "no-store"},
        ) from exc
    if payload is None:
        raise HTTPException(
            status_code=503, detail="Sales data is loading",
            headers={"Retry-After": "10", "Cache-Control": "no-store"},
        )
    return payload


@api_router.get("/sales/pvp/{sale_id}")
async def get_pvp_sale_detail(sale_id: int = ApiPath(..., ge=1)):
    """One sale's details, read on demand (the map copy only holds the compact fields)."""
    store = get_pvp_sales_store()
    if not store.available:
        raise HTTPException(status_code=503, detail="Sales data unavailable")
    try:
        detail = await store.sale_detail(sale_id)
    except Exception as exc:
        logger.warning("PVP sale detail %s failed: %s", sale_id, exc)
        raise HTTPException(status_code=503, detail="Sales data unavailable") from exc
    if detail is None:
        raise HTTPException(status_code=404, detail="Sale not found")
    return detail


async def proxy_sales_map_points(request: Request):
    """Proxy the sales map feed without turning land-registry into an open proxy.

    The sales application owns the sales database and authentication.  The
    standalone map can still consume its exact ``/sales/map-points`` contract
    through one same-origin endpoint when ``LAND_REGISTRY_SALES_BASE_URL`` is
    configured (default: the local sales service on port 8016).
    """
    base_url = os.getenv("LAND_REGISTRY_SALES_BASE_URL", "http://127.0.0.1:8016").rstrip("/")
    target = f"{base_url}/sales/map-points"
    params = list(request.query_params.multi_items())
    headers = {"Accept": "application/json"}
    for name in ("authorization", "cookie"):
        value = request.headers.get(name)
        if value:
            headers[name] = value
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            response = await client.get(target, params=params, headers=headers)
        content_type = response.headers.get("content-type", "application/json")
        return JSONResponse(
            content=response.json() if "json" in content_type else {"error": "sales feed returned a non-JSON response"},
            status_code=response.status_code,
        )
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Sales map feed unavailable at %s: %s", target, exc)
        return JSONResponse(
            {"error": "sales map feed unavailable", "source": target},
            status_code=503,
        )


@api_router.get("/sales/geo-layers")
async def proxy_sales_geo_layers(request: Request):
    """Proxy optional region/province/municipality sales statistics."""
    target = os.getenv("LAND_REGISTRY_SALES_GEO_LAYERS_URL", "").strip()
    if not target:
        return JSONResponse({"error": "sales geographic statistics are not configured"}, status_code=503)
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            response = await client.get(target, headers={"Accept": "application/json", "Cookie": request.headers.get("cookie", "")})
        return JSONResponse(content=response.json(), status_code=response.status_code)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Sales geographic layers unavailable at %s: %s", target, exc)
        return JSONResponse({"error": "sales geographic statistics unavailable"}, status_code=503)


def get_user_id_from_clerk_user(user: Optional[ClerkUser]) -> Optional[str]:
    """Extract user ID from verified ClerkUser object."""
    if user is None:
        return None
    return user.id

def get_user_directory(user_id: str) -> Path:
    """Get user-specific directory for storing drawings"""
    # Create a hash of user_id for directory name (privacy)
    user_hash = hashlib.sha256(user_id.encode()).hexdigest()[:16]
    return Path("drawn_polygons") / f"user_{user_hash}"

# Get root folder for file paths
root_folder = os.path.dirname(__file__)


# ============================================================================
# File Upload & Processing Endpoints
# ============================================================================

_UPLOAD_EXTENSIONS = ('.qpkg', '.gpkg', '.fgb')


@api_router.post("/upload-qpkg/")
async def upload_qpkg(file: UploadFile = File(...)):
    """Upload and process QPKG, GPKG, or FlatGeobuf file"""
    if not any(file.filename.endswith(ext) for ext in _UPLOAD_EXTENSIONS):
        raise HTTPException(status_code=400, detail="File must be a QPKG, GPKG, or FGB file")

    # Extract and process the uploaded file
    suffix = Path(file.filename).suffix or '.qpkg'
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as temp_file:
        content = await file.read()
        temp_file.write(content)
        temp_file_path = temp_file.name

    try:
        geojson_data = extract_qpkg_data(temp_file_path)
        if not geojson_data:
            raise HTTPException(status_code=400, detail="No geospatial data found in QPKG")

        # Add feature IDs if not present (current_gdf is set in extract_qpkg_data)
        gdf = get_current_gdf()
        if gdf is not None and 'feature_id' not in gdf.columns:
            gdf['feature_id'] = range(len(gdf))

        return {"geojson": json.loads(geojson_data)}

    finally:
        Path(temp_file_path).unlink(missing_ok=True)


@api_router.post("/generate-map/")
async def generate_map(file: UploadFile = File(...), _user=Depends(get_current_user)):
    """Generate map HTML from QPKG, GPKG, or FlatGeobuf file"""
    if not any(file.filename.endswith(ext) for ext in _UPLOAD_EXTENSIONS):
        raise HTTPException(status_code=400, detail="File must be a QPKG, GPKG, or FGB file")

    # Save uploaded file temporarily
    file_suffix = Path(file.filename).suffix or '.qpkg'
    with tempfile.NamedTemporaryFile(delete=False, suffix=file_suffix) as temp_file:
        content = await file.read()
        temp_file.write(content)
        temp_file_path = temp_file.name

    try:
        # Extract geospatial data
        geojson_data = extract_qpkg_data(temp_file_path)
        if not geojson_data:
            raise HTTPException(status_code=400, detail="No geospatial data found in QPKG")

        geojson_dict = json.loads(geojson_data)

        # Create folium map
        import folium
        m = folium.Map(
            location=[41.8719, 12.5674],  # Center on Italy
            zoom_start=6,
            tiles='OpenStreetMap'
        )

        # Add additional basemap options
        folium.TileLayer(
            tiles='https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}',
            attr='Esri',
            name='Satellite',
            overlay=False,
            control=True
        ).add_to(m)

        # Add GeoJSON layer
        folium.GeoJson(
            geojson_dict,
            style_function=lambda _: {
                'fillColor': 'blue',
                'color': 'black',
                'weight': 2,
                'fillOpacity': 0.7,
            },
            tooltip=folium.features.GeoJsonTooltip(
                fields=list(geojson_dict['features'][0]['properties'].keys()) if geojson_dict['features'] else [],
                aliases=list(geojson_dict['features'][0]['properties'].keys()) if geojson_dict['features'] else [],
                localize=True
            )
        ).add_to(m)

        # # Add Python-generated Folium controls
        # m = map_controls.generate_folium_controls(m)

        # Fit bounds
        bounds = []
        for feature in geojson_dict['features']:
            if feature['geometry']['type'] == 'Point':
                coords = feature['geometry']['coordinates']
                bounds.append([coords[1], coords[0]])  # lat, lon

        if bounds:
            m.fit_bounds(bounds)

        return HTMLResponse(m._repr_html_())

    finally:
        # Clean up temp file
        Path(temp_file_path).unlink(missing_ok=True)


# ============================================================================
# Spatial Analysis Endpoints
# ============================================================================

@api_router.post("/get-adjacent-polygons/")
async def get_adjacent_polygons(selection: PolygonSelection):
    """Get selected polygon and its adjacent polygons."""
    current_gdf = get_current_gdf()

    if current_gdf is None:
        raise HTTPException(
            status_code=400,
            detail="No data loaded. Please load cadastral files first."
        )

    try:
        from shapely.geometry import shape as shapely_shape

        logger.info(
            f"Finding adjacent polygons for feature {selection.feature_id} "
            f"using method {selection.touch_method}"
        )
        logger.debug(f"GeoDataFrame has {len(current_gdf)} features")

        # Use the geometry sent by the client — avoids positional-index mismatch
        # when feature_id from a streamed/FGB layer doesn't line up with current_gdf row order.
        selected_geom = shapely_shape(selection.geometry)

        adjacent_indices = find_adjacent_polygons_by_geometry(
            current_gdf, selected_geom, selection.touch_method
        )

        logger.info(f"Found {len(adjacent_indices)} adjacent polygons")

        # Resolve adjacent feature_id values for frontend highlighting
        if "feature_id" in current_gdf.columns:
            adjacent_feature_ids = current_gdf.loc[adjacent_indices, "feature_id"].tolist()
        else:
            adjacent_feature_ids = list(adjacent_indices)

        # Build result GeoJSON (adjacent polygons only; selected is already on the map)
        if adjacent_indices:
            filtered_gdf = current_gdf.loc[adjacent_indices].copy()
            filtered_gdf["selection_type"] = "adjacent"
            geojson_data = json.loads(filtered_gdf.to_json())
        else:
            geojson_data = {"type": "FeatureCollection", "features": []}

        return {
            "geojson": geojson_data,
            "selected_id": selection.feature_id,
            "adjacent_ids": adjacent_feature_ids,
            "total_count": len(adjacent_indices) + 1,
        }

    except Exception as e:
        logger.exception(f"Error in get_adjacent_polygons: {e}")
        raise HTTPException(status_code=500, detail=f"Error processing selection: {str(e)}")


@api_router.get("/get-attributes/")
async def get_attributes():
    """Get all feature attributes from the loaded geospatial data"""
    current_gdf = get_current_gdf()

    if current_gdf is None:
        raise HTTPException(status_code=400, detail="No data loaded. Please upload a QPKG or GPKG file first.")

    try:
        # Convert GeoDataFrame to a list of dictionaries (excluding geometry)
        attributes_data = []
        for idx, row in current_gdf.iterrows():
            row_data = {"index": idx}
            for col in current_gdf.columns:
                if col != 'geometry':  # Exclude geometry column
                    value = row[col]
                    # Convert numpy types to Python types for JSON serialization
                    if hasattr(value, 'item'):
                        value = value.item()
                    elif hasattr(value, 'tolist'):
                        value = value.tolist()
                    row_data[col] = value
            attributes_data.append(row_data)

        # Get column information
        columns = [col for col in current_gdf.columns if col != 'geometry']

        return {
            "columns": columns,
            "data": attributes_data,
            "total_features": len(current_gdf)
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error getting attributes: {str(e)}")


@api_router.get("/search/comuni", response_model=ComuniSearchResponse)
async def search_comuni():
    """Return the sorted list of unique ADMINISTRATIVEUNIT values in the current dataset."""
    current_gdf = get_current_gdf()
    if current_gdf is None or current_gdf.empty:
        return {"comuni": []}

    col = "ADMINISTRATIVEUNIT"
    if col not in current_gdf.columns:
        return {"comuni": []}

    comuni = sorted(
        str(v).strip().upper()
        for v in current_gdf[col].dropna().unique()
        if str(v).strip()
    )
    return {"comuni": comuni}


@api_router.get(
    "/search/parcels",
    response_model=GeoJSONFeatureCollection,
    response_model_exclude_none=True,
)
async def search_parcels(
    comune: str,
    foglio: Optional[str] = None,
    particella: Optional[str] = None,
    subalterno: Optional[str] = None,
):
    """
    Search parcels in the loaded dataset by comune (required) plus optional
    foglio, particella, and subalterno filters.

    Returns a GeoJSON FeatureCollection of matching parcels.
    """
    current_gdf = get_current_gdf()
    if current_gdf is None or current_gdf.empty:
        raise HTTPException(status_code=400, detail="No data loaded. Please load cadastral files first.")

    comune = comune.strip().upper()
    foglio = (foglio or "").strip()
    particella = (particella or "").strip()
    subalterno = (subalterno or "").strip()

    import re

    def _parse_ref(ref: str):
        """Parse NATIONALCADASTRALREFERENCE: {COMUNE}_{FOGLIO_PADDED}.{PARTICELLA}[/{SUB}]"""
        if not ref:
            return "", "", ""
        without_comune = re.sub(r"^[^_]+_", "", ref)
        dot_idx = without_comune.find(".")
        if dot_idx == -1:
            return re.sub(r"^0+", "", without_comune) or without_comune, "", ""
        f = re.sub(r"^0+", "", without_comune[:dot_idx]) or without_comune[:dot_idx]
        rest = without_comune[dot_idx + 1:]
        slash_idx = rest.find("/")
        p = rest if slash_idx == -1 else rest[:slash_idx]
        s = "" if slash_idx == -1 else rest[slash_idx + 1:]
        return f, p, s

    mask = pd.Series([True] * len(current_gdf), index=current_gdf.index)

    # Filter by comune
    if "ADMINISTRATIVEUNIT" in current_gdf.columns:
        mask &= current_gdf["ADMINISTRATIVEUNIT"].fillna("").str.strip().str.upper() == comune

    matches = current_gdf[mask].copy()

    if foglio or particella or subalterno:
        def _row_matches(row) -> bool:
            props = row.to_dict()
            ref = str(props.get("NATIONALCADASTRALREFERENCE", "") or
                      props.get("NATIONALCADASTRALZONINGREFERENCE", ""))
            pf, pp, ps = _parse_ref(ref)

            f_val = str(props.get("foglio") or props.get("FOGLIO") or pf or "").strip()
            p_val = str(props.get("LABEL") or props.get("particella") or props.get("PARTICELLA") or pp or "").strip()
            s_val = str(props.get("subalterno") or props.get("SUBALTERNO") or props.get("sub") or ps or "").strip()

            if foglio and f_val != foglio:
                return False
            if particella and p_val != particella:
                return False
            if subalterno and s_val != subalterno:
                return False
            return True

        matches = matches[matches.apply(_row_matches, axis=1)]

    count = len(matches)
    if count == 0:
        return {
            "type": "FeatureCollection",
            "features": [],
            "count": 0,
            "metadata": _geojson_lineage(
                "land-registry.loaded-dataset", "loaded-cadastral", "active in-memory dataset"
            ),
        }

    geojson = json.loads(matches.to_json())
    geojson["features"] = [_attach_parcel_identity(feature) for feature in geojson.get("features", [])]
    geojson["count"] = count
    geojson["metadata"] = _geojson_lineage(
        "land-registry.loaded-dataset", "loaded-cadastral", "active in-memory dataset"
    )
    return geojson


# ============================================================================
# Cadastral Data Endpoints
# ============================================================================

@api_router.get("/get-cadastral-structure/")
async def get_cadastral_structure(include_metadata: bool = False):
    """
    Get the Italian cadastral data structure (from local files, S3, or JSON)

    Args:
        include_metadata: If True, includes cache metadata and statistics in response
    """
    try:
        # Use the centralized cadastral utils to load data
        import asyncio
        from land_registry.cadastral_utils import load_cadastral_structure

        # Offloaded — a cold cache triggers a full local-directory scan that
        # must not block the event loop (see main.py's /map route).
        cadastral = await asyncio.to_thread(load_cadastral_structure)

        if not cadastral:
            raise HTTPException(status_code=404, detail="Cadastral structure data not available")

        if include_metadata:
            # Return data with metadata
            return {
                'data': cadastral.data,
                'metadata': {
                    'cache': cadastral.cache_metadata(),
                    'statistics': {
                        'total_regions': cadastral.total_regions,
                        'total_provinces': cadastral.total_provinces,
                        'total_municipalities': cadastral.total_municipalities,
                        'total_files': cadastral.total_files
                    }
                }
            }
        else:
            # Return just the data (backward compatible)
            return cadastral.data

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading cadastral structure: {str(e)}")


@api_router.get("/cadastral-cache-info", response_model=CadastralCacheInfoResponse)
async def get_cadastral_cache_info():
    """
    Get information about the cadastral data cache.
    Returns cache age, source (local/S3/JSON), statistics, and file availability.
    """
    try:
        import asyncio
        from land_registry.cadastral_utils import load_cadastral_structure

        cadastral = await asyncio.to_thread(load_cadastral_structure)

        if not cadastral:
            raise HTTPException(status_code=404, detail="Cadastral structure data not available")

        # Get cache metadata
        cache_info = cadastral.cache_metadata()

        # Get statistics
        stats = {
            'total_regions': cadastral.total_regions,
            'total_provinces': cadastral.total_provinces,
            'total_municipalities': cadastral.total_municipalities,
            'total_files': cadastral.total_files
        }

        # Get file availability stats
        availability = cadastral.get_file_availability_stats()

        return {
            'cache': cache_info,
            'statistics': stats,
            'file_availability': availability
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting cadastral cache info: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting cache info: {str(e)}")


def _load_cadastral_json() -> dict:
    """Return the cadastral structure dict via the S3-aware cached loader."""
    from land_registry.cadastral_utils import load_cadastral_structure
    try:
        cadastral = load_cadastral_structure()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading cadastral structure: {str(e)}")
    if not cadastral:
        raise HTTPException(status_code=404, detail="Cadastral structure data not available")
    return cadastral.data


@api_router.get("/get-regions/")
async def get_regions():
    """Get list of all regions."""
    # Explore only needs the first cascade level. Listing the region
    # directories avoids scanning every municipality/file before the select
    # can render; the deeper endpoints remain lazy.
    from land_registry.cadastral_utils import list_local_cadastral_regions

    import asyncio
    local_regions = await asyncio.to_thread(list_local_cadastral_regions)
    if local_regions:
        return {"regions": local_regions}
    data = await asyncio.to_thread(_load_cadastral_json)
    return {"regions": sorted(data.keys())}


@api_router.get("/get-provinces/")
async def get_provinces(regions: str = None):
    """Get provinces, optionally filtered by comma-separated region names."""
    from land_registry.cadastral_utils import (
        list_local_cadastral_provinces,
        list_local_cadastral_regions,
    )

    import asyncio
    region_list = (
        [r.strip() for r in regions.split(',')]
        if regions else await asyncio.to_thread(list_local_cadastral_regions)
    )
    local_provinces = await asyncio.to_thread(list_local_cadastral_provinces, region_list)
    if local_provinces:
        return {"provinces": local_provinces}
    data = await asyncio.to_thread(_load_cadastral_json)
    region_list = [r.strip() for r in regions.split(',')] if regions else list(data.keys())
    provinces: set[str] = set()
    for r in region_list:
        if r in data:
            provinces.update(data[r].keys())
    return {"provinces": sorted(provinces)}


@api_router.get("/get-municipalities/")
async def get_municipalities(regions: str = None, provinces: str = None):
    """Get municipalities, optionally filtered by region and/or province."""
    from land_registry.cadastral_utils import (
        list_local_cadastral_municipalities,
        list_local_cadastral_regions,
        list_local_cadastral_provinces,
    )

    import asyncio
    region_list = (
        [r.strip() for r in regions.split(',')]
        if regions else await asyncio.to_thread(list_local_cadastral_regions)
    )
    province_list = (
        [p.strip() for p in provinces.split(',')]
        if provinces else await asyncio.to_thread(list_local_cadastral_provinces, region_list)
    )
    local_municipalities = await asyncio.to_thread(
        list_local_cadastral_municipalities, region_list, province_list
    )
    if local_municipalities:
        return {"municipalities": local_municipalities}
    data = await asyncio.to_thread(_load_cadastral_json)
    region_list = [r.strip() for r in regions.split(',')] if regions else list(data.keys())
    province_list = [p.strip() for p in provinces.split(',')] if provinces else None
    municipalities = []
    for region_name in region_list:
        if region_name not in data:
            continue
        target_provinces = province_list if province_list else list(data[region_name].keys())
        for province_code in target_provinces:
            if province_code not in data[region_name]:
                continue
            for muni_key, muni in data[region_name][province_code].items():
                municipalities.append({
                    "key": f"{region_name}|{province_code}|{muni_key}",
                    "name": muni.get('name', muni_key),
                    "code": muni.get('code', 'N/A'),
                    "region": region_name,
                    "province": province_code,
                    "files": muni.get('files', []),
                    "files_count": len(muni.get('files', [])),
                })
    municipalities.sort(key=lambda x: x['name'])
    return {"municipalities": municipalities}


# ============================================================================
# Public Geo Data Endpoints
# ============================================================================

@api_router.post("/load-public-geo-data/")
async def load_public_geo_data(request: PublicGeoDataRequest):
    """Load geo data directly from the public catasto-2025 bucket using unsigned access"""
    try:
        # Create unsigned S3 client (no credentials needed for public bucket)
        s3 = boto3.client("s3", config=Config(signature_version=UNSIGNED))

        bucket = "catasto-2025"
        key = request.s3_key

        logger.info(f"Loading geo data from s3://{bucket}/{key}")

        # Get the object into memory
        obj = s3.get_object(Bucket=bucket, Key=key)
        body = obj["Body"]

        # Save to an in-memory file-like object
        file_like = BytesIO(body.read())

        # Read directly with geopandas
        gdf = gpd.read_file(file_like, layer=request.layer)

        # Add feature IDs if not present
        if 'feature_id' not in gdf.columns:
            gdf['feature_id'] = range(len(gdf))

        # Set as current global data using proper setter
        set_current_gdf(gdf)

        # Convert to GeoJSON for response
        geojson_data = json.loads(gdf.to_json())

        logger.info(f"Successfully loaded {len(gdf)} features from {key}")

        return {
            "success": True,
            "geojson": geojson_data,
            "feature_count": len(gdf),
            "s3_key": key,
            "layer": request.layer,
            "bucket": bucket,
            "crs": str(gdf.crs) if gdf.crs else None,
            "columns": list(gdf.columns),
            "geometry_type": gdf.geometry.geom_type.iloc[0] if len(gdf) > 0 else None
        }

    except Exception as e:
        error_msg = f"Error loading geo data from s3://{bucket}/{key}: {str(e)}"
        logger.error(error_msg)
        raise HTTPException(status_code=500, detail=error_msg)


@api_router.get("/load-example-geo-data/")
async def load_example_geo_data():
    """Load example geo data from ACCIANO municipality for testing"""
    example_request = PublicGeoDataRequest(
        s3_key="ITALIA/ABRUZZO/AQ/A018_ACCIANO/A018_ACCIANO_map.gpkg",
        layer=0
    )
    return await load_public_geo_data(example_request)


@api_router.post("/load-spatialite/")
async def load_spatialite_data(request: SpatialiteQueryRequest):
    """
    Load geo data from the configured SpatiaLite database with optional filters.
    """
    try:
        gdf = load_spatialite_layer(
            table=request.table,
            conditions=request.conditions,
            limit=request.limit,
            layer_type=request.layer_type,
        )

        if gdf is None or gdf.empty:
            return {
                "success": True,
                "feature_count": 0,
                "geojson": None,
                "message": "No features found for the given query.",
            }

        if 'feature_id' not in gdf.columns:
            gdf['feature_id'] = range(len(gdf))

        # Persist current dataset for map/table endpoints
        set_current_gdf(gdf)

        geojson_data = json.loads(gdf.to_json())

        return {
            "success": True,
            "feature_count": len(gdf),
            "columns": list(gdf.columns),
            "geojson": geojson_data,
            "crs": str(gdf.crs) if gdf.crs else None,
            "table": request.table or None,
        }
    except Exception as e:
        logger.error(f"Error loading SpatiaLite data: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error loading SpatiaLite data: {str(e)}")


# ============================================================================
# S3 & File Management Endpoints
# ============================================================================

@api_router.get("/load-cadastral-files/{file_path:path}")
async def load_cadastral_file(file_path: str):
    """Load a single cadastral file from local storage or S3 as GeoJSON."""
    if not file_path:
        raise HTTPException(status_code=400, detail="No file path specified")

    try:
        logger.info(f"Starting load_cadastral_file with file: {file_path}")

        # Ensure proper S3 key format
        s3_key = file_path if file_path.startswith('ITALIA/') else f"ITALIA/{file_path}"

        if cadastral_settings.use_local_files:
            local_path = _resolve_local_cadastral_path(file_path, get_cadastral_data_root())
            if not local_path.exists():
                raise HTTPException(status_code=404, detail=f"File not found: {file_path}")
            source_path = str(local_path)
            logger.info(f"Loading from local storage: {source_path}")
        else:
            # Public S3 access is retained for production deployments.
            from io import BytesIO

            s3_client = boto3.client("s3", config=Config(signature_version=UNSIGNED))
            bucket = s3_settings.s3_bucket_name
            logger.info(f"Loading from S3: {bucket}/{s3_key}")
            obj = s3_client.get_object(Bucket=bucket, Key=s3_key)
            source_path = BytesIO(obj["Body"].read())
            source_path.seek(0)

        logger.debug("Attempting to read with geopandas...")
        gdf = gpd.read_file(source_path, layer=0)
        logger.info(f"Successfully read GeoDataFrame with {len(gdf)} features, columns: {list(gdf.columns)}")

        # Add feature IDs if not present
        if 'feature_id' not in gdf.columns:
            gdf['feature_id'] = range(len(gdf))

        # Convert to GeoJSON
        geojson_data = json.loads(gdf.to_json())
        logger.info("Successfully converted to GeoJSON")

        # Update global current_gdf using proper setter
        set_current_gdf(gdf)

        return {
            "success": True,
            "message": "Successfully loaded cadastral file",
            "name": os.path.basename(file_path),
            "filename": os.path.basename(file_path),
            "file": s3_key,
            "feature_count": len(gdf),
            "geojson": geojson_data
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error loading cadastral file: {type(e).__name__}: {e}")
        import traceback
        logger.debug(f"Full traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Error loading cadastral file: {str(e)}")


# Rate limiting for anonymous endpoints (simple in-memory counter)
_anonymous_save_timestamps: list = []
ANONYMOUS_RATE_LIMIT = 10  # Max requests per minute
ANONYMOUS_RATE_WINDOW = 60  # Window in seconds
MAX_ANONYMOUS_FEATURES = 100  # Max features per save
MAX_ANONYMOUS_FILE_SIZE = 1024 * 1024  # 1MB max


@api_router.post("/save-drawn-polygons-anonymous/")
async def save_drawn_polygons_anonymous(request: DrawnPolygonsRequest):
    """
    Save drawn polygons as JSON file (anonymous, no auth required).

    SECURITY: Rate limited to 10 requests/minute, max 100 features, max 1MB.
    For larger/frequent saves, use authenticated endpoint.
    """
    import time

    # Rate limiting check
    current_time = time.time()
    # Clean old timestamps
    _anonymous_save_timestamps[:] = [t for t in _anonymous_save_timestamps if current_time - t < ANONYMOUS_RATE_WINDOW]

    if len(_anonymous_save_timestamps) >= ANONYMOUS_RATE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded. Max {ANONYMOUS_RATE_LIMIT} requests per {ANONYMOUS_RATE_WINDOW} seconds."
        )

    # Check feature count
    features = request.geojson.get("features", [])
    if len(features) > MAX_ANONYMOUS_FEATURES:
        raise HTTPException(
            status_code=400,
            detail=f"Too many features ({len(features)}). Max {MAX_ANONYMOUS_FEATURES} for anonymous saves."
        )

    # Check approximate size
    geojson_str = json.dumps(request.geojson)
    if len(geojson_str) > MAX_ANONYMOUS_FILE_SIZE:
        raise HTTPException(
            status_code=400,
            detail=f"Request too large ({len(geojson_str)} bytes). Max {MAX_ANONYMOUS_FILE_SIZE} bytes."
        )

    try:
        # Record this request for rate limiting
        _anonymous_save_timestamps.append(current_time)

        # Create a unique filename with timestamp
        timestamp = pd.Timestamp.now().strftime("%Y%m%d_%H%M%S")
        filename = f"drawn_polygons_{timestamp}.json"
        filepath = Path("drawn_polygons") / filename

        # Create directory if it doesn't exist
        filepath.parent.mkdir(exist_ok=True)

        # Save GeoJSON data
        with open(filepath, 'w', encoding='utf-8') as f:
            json.dump(request.geojson, f, indent=2, ensure_ascii=False)

        logger.info(f"Anonymous save: {filename} with {len(features)} features")

        return {
            "message": "Polygons saved successfully",
            "filename": filename,
            "filepath": str(filepath),
            "feature_count": len(features)
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error saving drawn polygons: {str(e)}")


def _resolve_local_cadastral_path(file_path: str, local_root: str) -> Path:
    """Resolve a client cadastral path against the configured local root.

    API/S3 paths are rooted at ``ITALIA/`` while the development setting
    points directly at ``.../catasto/ITALIA``.  Joining those values verbatim
    produced ``.../ITALIA/ITALIA/...`` and made every local load fail.  Keep
    accepting both path forms because older clients omit the S3 prefix.
    """
    root = Path(local_root).resolve()
    relative = Path(file_path)
    if relative.parts and relative.parts[0].casefold() == "italia" and root.name.casefold() == "italia":
        relative = Path(*relative.parts[1:])

    resolved = (root / relative).resolve()
    if resolved != root and root not in resolved.parents:
        raise ValueError(f"Invalid local cadastral path: {file_path}")
    return resolved


def _load_single_file(file_path: str, use_local: bool, local_root: str, s3_client, bucket: str) -> dict:
    """
    Load a single cadastral file from local filesystem or S3.
    This function is designed to be run in parallel using ThreadPoolExecutor.

    Returns a dict with either 'gdf' and 'layer_data' on success, or 'error' on failure.
    """
    try:
        source_path = None
        file_like = None

        if use_local and local_root:
            # Load from local filesystem
            local_file_path = _resolve_local_cadastral_path(file_path, local_root)

            if not local_file_path.exists():
                return {"error": f"File not found: {local_file_path}", "file_path": file_path}

            source_path = str(local_file_path)
        else:
            # Load from S3
            s3_key = file_path if file_path.startswith('ITALIA/') else f"ITALIA/{file_path}"

            # Get the object from S3
            obj = s3_client.get_object(Bucket=bucket, Key=s3_key)
            body = obj["Body"]

            # Save to an in-memory file-like object
            file_like = BytesIO(body.read())
            file_like.seek(0)
            source_path = file_like

        # Try normal loading first with GDAL configured to accept invalid geometries
        import os as _os
        # Set GDAL options to be more lenient with geometry errors
        old_ogr_skip = _os.environ.get('OGR_GEOMETRY_ACCEPT_UNCLOSED_RING')
        _os.environ['OGR_GEOMETRY_ACCEPT_UNCLOSED_RING'] = 'YES'

        try:
            gdf = gpd.read_file(source_path, layer=0)
        except Exception as geom_error:
            # Check if it's a geometry error (unclosed rings, etc.)
            error_str = str(geom_error).lower()
            is_geometry_error = any(x in error_str for x in [
                'linearring', 'closed', 'geometry', 'illegal', 'invalid',
                'ring', 'polygon', 'coordinate', 'ogr'
            ])
            if is_geometry_error:
                logger.warning(f"Geometry error in {file_path}, attempting repair load: {geom_error}")

                # For GeoPackage files, try reading with SQL and make_valid
                if file_path.endswith('.gpkg'):
                    import sqlite3
                    from shapely import wkb
                    from shapely.validation import make_valid

                    if isinstance(source_path, BytesIO):
                        # Write BytesIO to temp file for sqlite access
                        import tempfile
                        with tempfile.NamedTemporaryFile(suffix='.gpkg', delete=False) as tmp:
                            tmp.write(source_path.getvalue())
                            tmp_path = tmp.name
                    else:
                        tmp_path = source_path

                    try:
                        conn = sqlite3.connect(tmp_path)

                        # Find the geometry table
                        cursor = conn.execute(
                            "SELECT table_name FROM gpkg_geometry_columns LIMIT 1"
                        )
                        table_name = cursor.fetchone()[0]

                        # Read all data including raw geometry bytes
                        df = pd.read_sql_query(f"SELECT * FROM {table_name}", conn)
                        conn.close()

                        # Find geometry column
                        geom_col = None
                        for col in df.columns:
                            if col.lower() in ('geom', 'geometry', 'shape'):
                                geom_col = col
                                break

                        if geom_col and geom_col in df.columns:
                            # Parse WKB geometries with repair
                            geometries = []
                            for raw_geom in df[geom_col]:
                                if raw_geom is None:
                                    geometries.append(None)
                                    continue
                                try:
                                    # GeoPackage uses standard WKB with a header
                                    # Skip first 8 bytes (GP header) if present
                                    if isinstance(raw_geom, bytes) and len(raw_geom) > 8:
                                        # Check for "GP" magic bytes
                                        if raw_geom[:2] == b'GP':
                                            # Parse GeoPackage header to find WKB offset
                                            flags = raw_geom[3]
                                            envelope_type = (flags >> 1) & 0x07
                                            envelope_sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
                                            header_size = 8 + envelope_sizes.get(envelope_type, 0)
                                            wkb_data = raw_geom[header_size:]
                                        else:
                                            wkb_data = raw_geom

                                        geom = wkb.loads(wkb_data)
                                        if not geom.is_valid:
                                            geom = make_valid(geom)
                                        geometries.append(geom)
                                    else:
                                        geometries.append(None)
                                except Exception as parse_err:
                                    logger.debug(f"Failed to parse geometry: {parse_err}")
                                    geometries.append(None)

                            # Drop the raw geometry column and create GeoDataFrame
                            df = df.drop(columns=[geom_col])
                            gdf = gpd.GeoDataFrame(df, geometry=geometries, crs="EPSG:4326")

                            # Remove null geometries
                            gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty]
                            logger.info(f"Repair-loaded {len(gdf)} features from {file_path}")
                        else:
                            raise ValueError(f"No geometry column found in {file_path}")

                    finally:
                        # Clean up temp file if we created one
                        if isinstance(source_path, BytesIO):
                            import os as _os
                            try:
                                _os.unlink(tmp_path)
                            except:
                                pass
                else:
                    # For non-GPKG files, re-raise
                    raise
            else:
                raise

        # Repair invalid geometries (e.g., unclosed rings, self-intersections)
        # This fixes common issues like "Points of LinearRing do not form a closed linestring"
        from shapely.validation import make_valid
        invalid_count = (~gdf.geometry.is_valid).sum()
        if invalid_count > 0:
            logger.warning(f"Repairing {invalid_count} invalid geometries in {file_path}")
            gdf['geometry'] = gdf.geometry.apply(lambda g: make_valid(g) if g is not None and not g.is_valid else g)
            # Remove any null geometries that couldn't be repaired
            gdf = gdf[~gdf.geometry.is_empty & gdf.geometry.notna()]

        # Add layer identifier and feature IDs
        layer_name = os.path.basename(file_path)
        gdf['layer_name'] = layer_name
        gdf['source_file'] = file_path

        if 'feature_id' not in gdf.columns:
            gdf['feature_id'] = range(len(gdf))

        # Calculate area in hectares (assuming EPSG:4326, convert to metric)
        try:
            # Project to equal-area CRS for accurate area calculation
            gdf_projected = gdf.to_crs('EPSG:3857')  # Web Mercator for quick calculation
            gdf['area_m2'] = gdf_projected.geometry.area
            gdf['area_ha'] = (gdf['area_m2'] / 10000).round(2)  # Hectares with 2 decimal places
            gdf['area_display'] = gdf['area_ha'].apply(lambda x: f"{x:.2f} ha" if x >= 0.01 else f"{int(x * 10000)} m²")
        except Exception as area_err:
            logger.debug(f"Could not calculate area: {area_err}")
            gdf['area_display'] = 'N/A'

        # Restore GDAL environment variable
        if old_ogr_skip is None:
            _os.environ.pop('OGR_GEOMETRY_ACCEPT_UNCLOSED_RING', None)
        else:
            _os.environ['OGR_GEOMETRY_ACCEPT_UNCLOSED_RING'] = old_ogr_skip

        return {
            "gdf": gdf,
            "layer_name": layer_name,
            "file_path": file_path,
            "feature_count": len(gdf)
        }

    except Exception as e:
        # Restore GDAL environment variable on error too
        if 'old_ogr_skip' in locals():
            if old_ogr_skip is None:
                _os.environ.pop('OGR_GEOMETRY_ACCEPT_UNCLOSED_RING', None)
            else:
                _os.environ['OGR_GEOMETRY_ACCEPT_UNCLOSED_RING'] = old_ogr_skip
        return {"error": str(e), "file_path": file_path}


def _clip_cadastral_result(result: dict, bbox: Optional[List[float]]) -> dict:
    """Clip one loaded layer to a WGS84 viewport before GeoJSON serialization."""
    if not bbox or "gdf" not in result or result.get("error"):
        return result
    try:
        from shapely.geometry import box

        gdf = result["gdf"]
        if gdf.crs and str(gdf.crs).upper() not in {"EPSG:4326", "OGC:CRS84"}:
            gdf = gdf.to_crs("EPSG:4326")
        viewport = box(*bbox)
        clipped = gdf[gdf.geometry.intersects(viewport)].copy()
        result = dict(result)
        result["gdf"] = clipped
        result["feature_count"] = len(clipped)
        return result
    except Exception as exc:
        logger.warning("Could not clip cadastral layer to viewport: %s", exc)
        return result


@api_router.post("/load-cadastral-files/")
async def load_multiple_cadastral_files(request: CadastralFileRequest):
    """
    Load multiple cadastral files from local filesystem (development) or S3 (production).

    Optimized for performance with parallel file loading using ThreadPoolExecutor.
    """
    try:
        file_paths = request.file_paths
        clear_existing = request.clear_existing

        if not file_paths:
            raise HTTPException(status_code=400, detail="No file paths provided")

        # Check if we should use local files (development mode)
        use_local = cadastral_settings.use_local_files
        local_root = get_cadastral_data_root()

        # Clear existing data if requested (default behavior)
        if clear_existing:
            from land_registry.map import clear_current_layers
            clear_current_layers()
            set_current_gdf(None)
            logger.info("Cleared existing layers and GeoDataFrame")

        logger.info(f"Loading {len(file_paths)} cadastral files (use_local={use_local}, parallel=True)")

        # Create S3 client only if not using local files
        s3_client = None
        bucket = None
        if not use_local:
            s3_client = boto3.client("s3", config=Config(signature_version=UNSIGNED))
            bucket = s3_settings.s3_bucket_name

        # Use ThreadPoolExecutor for parallel file loading
        # Limit workers to avoid overwhelming I/O (local) or network (S3)
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import time

        start_time = time.time()
        max_workers = min(8, len(file_paths))  # Cap at 8 parallel workers

        results = []
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Submit all file loading tasks
            future_to_path = {
                executor.submit(
                    _load_single_file,
                    file_path,
                    use_local,
                    local_root,
                    s3_client,
                    bucket
                ): file_path
                for file_path in file_paths
            }

            # Collect results as they complete
            for future in as_completed(future_to_path):
                result = _clip_cadastral_result(future.result(), request.bbox)
                results.append(result)

        # Process results
        layers_data = {}
        all_gdfs = []
        total_features = 0

        for result in results:
            if "error" in result:
                # File loading failed
                layer_name = os.path.basename(result["file_path"])
                layers_data[layer_name] = {
                    "error": result["error"],
                    "source_file": result["file_path"]
                }
                logger.debug(f"Failed to load {result['file_path']}: {result['error']}")
            else:
                # File loaded successfully
                gdf = result["gdf"]
                layer_name = result["layer_name"]

                # Convert to GeoJSON for this layer
                layer_geojson = json.loads(gdf.to_json())

                layers_data[layer_name] = {
                    "geojson": layer_geojson,
                    "feature_count": result["feature_count"],
                    "source_file": result["file_path"],
                    "layer_name": layer_name
                }

                all_gdfs.append(gdf)
                total_features += result["feature_count"]

        load_time = time.time() - start_time
        logger.info(f"Parallel loading completed: {len(all_gdfs)} files, {total_features} features in {load_time:.2f}s")

        # Append new layers to existing layers data (for efficiency)
        existing_layers = get_current_layers() or {}

        # Merge new layers with existing ones
        combined_layers = existing_layers.copy()
        combined_layers.update(layers_data)

        set_current_layers(combined_layers)

        # Combine all GeoDataFrames and append to existing current_gdf (additive loading)
        new_bounds = None
        if all_gdfs:
            new_combined_gdf = gpd.pd.concat(all_gdfs, ignore_index=True)
            existing_gdf = get_current_gdf()

            # Calculate bounds of newly loaded data for zoom-to-new-layers feature
            try:
                bounds = new_combined_gdf.total_bounds  # [minx, miny, maxx, maxy]
                if bounds is not None and len(bounds) == 4:
                    new_bounds = {
                        "south": float(bounds[1]),  # miny = south
                        "west": float(bounds[0]),   # minx = west
                        "north": float(bounds[3]),  # maxy = north
                        "east": float(bounds[2])    # maxx = east
                    }
                    logger.debug(f"Calculated bounds for new layers: {new_bounds}")
            except Exception as e:
                logger.warning(f"Could not calculate bounds for new layers: {e}")

            if existing_gdf is not None and not existing_gdf.empty:
                # Append to existing data
                combined_gdf = gpd.pd.concat([existing_gdf, new_combined_gdf], ignore_index=True)
                combined_gdf['feature_id'] = range(len(combined_gdf))
                set_current_gdf(combined_gdf)
            else:
                # No existing data, use new data
                new_combined_gdf['feature_id'] = range(len(new_combined_gdf))
                set_current_gdf(new_combined_gdf)

        # Calculate totals for response
        final_gdf = get_current_gdf()
        total_existing_features = len(final_gdf) if final_gdf is not None else 0
        final_layers = get_current_layers() or {}

        successful_count = len([layer for layer in layers_data.values() if 'error' not in layer])
        failed_count = len([layer for layer in layers_data.values() if 'error' in layer])

        return {
            "success": True,
            "message": f"Loaded {successful_count} files ({total_features} features) in {load_time:.2f}s",
            "layers": layers_data,  # Only new layers for display
            "new_bounds": new_bounds,  # Bounds of newly loaded layers for zoom
            "total_layers": len(final_layers),  # Total including existing
            "new_layers": len(file_paths),
            "successful_layers": successful_count,
            "failed_layers": failed_count,
            "features_count": total_features,  # New features added
            "total_features_count": total_existing_features,  # Total features including existing
            "load_time_seconds": round(load_time, 2)
        }

    except HTTPException:
        # Re-raise HTTPExceptions directly (e.g., 400 errors for validation)
        raise
    except Exception as e:
        logger.error(f"Error loading multiple cadastral files: {e}")
        import traceback
        logger.debug(f"Full traceback: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Error loading cadastral files: {str(e)}")


@api_router.get("/test-load-endpoint/{test_path:path}")
async def test_load_endpoint(test_path: str):
    """Simple test endpoint to verify path parameter parsing"""
    return {
        "received_path": test_path,
        "s3_key": test_path if test_path.startswith('ITALIA/') else f"ITALIA/{test_path}",
        "basename": os.path.basename(test_path)
    }


@api_router.get("/test-s3-access/")
async def test_s3_access():
    """Test S3 access and return diagnostics"""
    diagnostics = {
        "configured_storage": None,
        "unsigned_client": None,
        "settings": {
            "bucket": s3_settings.s3_bucket_name,
            "region": s3_settings.s3_region,
            "has_credentials": bool(s3_settings.aws_access_key_id and s3_settings.aws_secret_access_key),
            "use_public_fallback": s3_settings.use_public_bucket_fallback
        }
    }

    # Test configured S3 storage
    try:
        s3_storage = get_s3_storage()
        test_key = "ITALIA/LOMBARDIA/BG/ABBADIA CERRETO_BG/ABBADIA CERRETO_MAP.qpkg"
        exists = s3_storage.file_exists(test_key)
        diagnostics["configured_storage"] = {
            "status": "success",
            "file_exists": exists
        }
    except Exception as e:
        diagnostics["configured_storage"] = {
            "status": "failed",
            "error": str(e)
        }

    # Test unsigned client
    try:
        s3_client = boto3.client("s3", config=Config(signature_version=UNSIGNED))
        bucket = s3_settings.s3_bucket_name
        test_key = "ITALIA/LOMBARDIA/BG/ABBADIA CERRETO_BG/ABBADIA CERRETO_MAP.qpkg"

        # Try to get bucket location
        try:
            location_response = s3_client.get_bucket_location(Bucket=bucket)
            bucket_region = location_response.get('LocationConstraint', 'us-east-1')
        except Exception as region_error:
            bucket_region = f"Error: {region_error}"

        # Try to access the file
        try:
            response = s3_client.head_object(Bucket=bucket, Key=test_key)
            file_access = {
                "exists": True,
                "size": response["ContentLength"],
                "content_type": response.get("ContentType", "Unknown")
            }
        except Exception as file_error:
            file_access = {
                "exists": False,
                "error": str(file_error)
            }

        diagnostics["unsigned_client"] = {
            "status": "initialized",
            "bucket_region": bucket_region,
            "file_access": file_access
        }

    except Exception as e:
        diagnostics["unsigned_client"] = {
            "status": "failed",
            "error": str(e)
        }

    return diagnostics


@api_router.get("/auction-properties/")
async def get_auction_properties():
    """Get auction properties as GeoJSON"""
    try:
        # First populate dummy data if database is empty
        properties = file_availability_db.get_auction_properties()
        if not properties:
            file_availability_db.populate_dummy_auction_data()
            properties = file_availability_db.get_auction_properties()

        if properties:
            # Convert database data to GeoJSON format
            features = []
            for prop in properties:
                feature = {
                    "type": "Feature",
                    "id": prop['id'],
                    "properties": {
                        "property_id": prop['property_id'],
                        "cadastral_code": prop['cadastral_code'],
                        "region": prop['region'],
                        "province": prop['province'],
                        "municipality": prop['municipality'],
                        "property_type": prop['property_type'],
                        "status": prop['status'],
                        "auction_date": prop['auction_date'],
                        "starting_price": prop['starting_price'],
                        "final_price": prop['final_price'],
                        "description": prop['description'],
                        "marker_color": {
                            'active': '#FF6B6B',
                            'sold': '#95E1D3',
                            'cancelled': '#FFA726'
                        }.get(prop['status'], '#FF6B6B'),
                        "marker_size": {
                            'residential': 8,
                            'commercial': 12,
                            'agricultural': 6,
                            'industrial': 10
                        }.get(prop['property_type'], 8)
                    },
                    "geometry": {
                        "type": "Point",
                        "coordinates": [prop['longitude'], prop['latitude']]
                    }
                }
                features.append(feature)

            geojson = {
                "type": "FeatureCollection",
                "features": features
            }

            return {
                "success": True,
                "count": len(features),
                "geojson": geojson
            }
        else:
            return {
                "success": True,
                "count": 0,
                "geojson": {"type": "FeatureCollection", "features": []}
            }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error getting auction properties: {str(e)}")


@api_router.get("/auction-properties/statistics/")
async def get_auction_statistics():
    """Get auction properties statistics"""
    try:
        stats = file_availability_db.get_auction_statistics()
        return {
            "success": True,
            "statistics": stats
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error getting auction statistics: {str(e)}")


@api_router.post("/auction-properties/populate/")
async def populate_auction_data():
    """Populate database with dummy auction properties"""
    try:
        count = file_availability_db.populate_dummy_auction_data()
        return {
            "success": True,
            "message": f"Populated {count} auction properties",
            "count": count
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error populating auction data: {str(e)}")


@api_router.post("/configure-s3/")
async def configure_s3(
    config: S3ConfigRequest,
    current_user: ClerkUser = Depends(get_current_superuser)
):
    """
    Configure S3 storage settings.

    SECURITY: Requires superuser/admin authentication.
    This endpoint modifies global storage configuration and should only be
    accessible to administrators.
    """
    try:
        # Create S3 settings from request (do NOT log secrets)
        s3_settings = S3Settings(
            s3_bucket_name=config.bucket_name,
            s3_region=config.region,
            s3_endpoint_url=config.endpoint_url,
            aws_access_key_id=config.access_key_id,
            aws_secret_access_key=config.secret_access_key
        )

        logger.info(f"Admin {current_user.id} configuring S3 bucket: {config.bucket_name}")

        # Configure the global S3 storage
        s3_storage = configure_s3_storage(s3_settings)

        # Test connection by trying to list files
        try:
            files = s3_storage.list_files(prefix="ITALIA/", suffix=".shp")
            return {
                "success": True,
                "message": "S3 configured successfully",
                "bucket_name": config.bucket_name,
                "region": config.region,
                "test_files_found": len(files[:5]),
                # Don't expose sample file names in response for security
            }
        except Exception as test_error:
            return {
                "success": True,
                "message": "S3 configured but connection test failed",
                "bucket_name": config.bucket_name,
                "region": config.region,
                "test_error": str(test_error)
            }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error configuring S3: {str(e)}")


@api_router.get("/s3-status/")
async def get_s3_status():
    """Get current S3 configuration status"""
    try:
        s3_storage = get_s3_storage()
        settings = s3_storage.settings

        # Test basic connectivity
        try:
            files = s3_storage.list_files(prefix="ITALIA/", suffix=".shp")
            connection_status = "connected"
            file_count = len(files)
        except Exception:
            connection_status = "error"
            file_count = 0

        return {
            "bucket_name": settings.s3_bucket_name,
            "region": settings.s3_region,
            "endpoint_url": settings.s3_endpoint_url,
            "has_credentials": bool(settings.aws_access_key_id and settings.aws_secret_access_key),
            "connection_status": connection_status,
            "cadastral_files_found": file_count
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error checking S3 status: {str(e)}")


# ============================================================================
# Control Management Endpoints
# ============================================================================

# @api_router.get("/get-controls/")
# async def get_controls():
#     """Get current control definitions and states"""
#     controls_data = {
#         "groups": [
#             {
#                 "id": group.id,
#                 "title": group.title,
#                 "position": group.position,
#                 "controls": [
#                     {
#                         "id": ctrl.id,
#                         "title": ctrl.title,
#                         "enabled": ctrl.enabled,
#                         "tooltip": ctrl.tooltip,
#                         "type": "button" if isinstance(ctrl, ControlButton) else "select",
#                         "icon": getattr(ctrl, 'icon', None),
#                         "onclick": getattr(ctrl, 'onclick', None),
#                         "options": getattr(ctrl, 'options', None),
#                         "onchange": getattr(ctrl, 'onchange', None),
#                         "default_value": getattr(ctrl, 'default_value', None)
#                     }
#                     for ctrl in group.controls
#                 ]
#             }
#             for group in map_controls.control_groups
#         ]
#     }
#     return controls_data


# @api_router.post("/update-control-state/")
# async def update_control_state(update: ControlStateUpdate):
#     """Update the state of a specific control"""
#     success = map_controls.update_control_state(update.control_id, update.enabled)
#     if success:
#         return {"success": True, "message": f"Control {update.control_id} updated"}
#     else:
#         raise HTTPException(status_code=404, detail=f"Control {update.control_id} not found")


# ============================================================================
# Session Data Endpoints
# ============================================================================

@api_router.get("/api/session/current-data")
async def get_current_session_data():
    """Get the current GeoDataFrame data as GeoJSON"""
    try:
        current_gdf = get_current_gdf()
        if current_gdf is not None and not current_gdf.empty:
            geojson_data = json.loads(current_gdf.to_json())
            return {
                "success": True,
                "data": geojson_data,
                "feature_count": len(geojson_data.get("features", [])),
                "has_data": True,
                "crs": str(current_gdf.crs) if current_gdf.crs else None,
                "bounds": current_gdf.bounds.to_dict() if hasattr(current_gdf, 'bounds') else None
            }
        else:
            return {
                "success": True,
                "data": None,
                "feature_count": 0,
                "has_data": False,
                "message": "No data currently loaded in session"
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error retrieving current session data: {str(e)}")


@api_router.get("/api/session/info")
async def get_session_info():
    """Get information about the current session state"""
    try:
        current_gdf = get_current_gdf()

        # Check if there's data loaded
        has_data = current_gdf is not None and not current_gdf.empty

        info = {
            "session_active": True,
            "has_data": has_data,
            "feature_count": len(current_gdf) if has_data else 0,
            "data_type": "geodataframe" if has_data else None,
            "crs": str(current_gdf.crs) if has_data and current_gdf.crs else None,
            "columns": list(current_gdf.columns) if has_data else [],
            "geometry_type": current_gdf.geometry.geom_type.iloc[0] if has_data and len(current_gdf) > 0 else None,
            "bounds": {
                "minx": float(current_gdf.bounds.minx.min()) if has_data else None,
                "miny": float(current_gdf.bounds.miny.min()) if has_data else None,
                "maxx": float(current_gdf.bounds.maxx.max()) if has_data else None,
                "maxy": float(current_gdf.bounds.maxy.max()) if has_data else None
            } if has_data else None
        }

        return info
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error retrieving session info: {str(e)}")


@api_router.get("/api/session/attributes")
async def get_current_data_attributes():
    """Get the attributes/properties of the current dataset"""
    try:
        current_gdf = get_current_gdf()
        if current_gdf is not None and not current_gdf.empty:
            # Get all unique attribute names and their data types
            attributes = {}
            for column in current_gdf.columns:
                if column != 'geometry':
                    dtype = str(current_gdf[column].dtype)
                    sample_values = current_gdf[column].dropna().head(5).tolist()
                    unique_count = current_gdf[column].nunique()

                    attributes[column] = {
                        "data_type": dtype,
                        "unique_values": unique_count,
                        "sample_values": sample_values,
                        "null_count": int(current_gdf[column].isnull().sum())
                    }

            return {
                "success": True,
                "attributes": attributes,
                "total_features": len(current_gdf),
                "total_attributes": len(attributes)
            }
        else:
            return {
                "success": True,
                "attributes": {},
                "total_features": 0,
                "total_attributes": 0,
                "message": "No data currently loaded"
            }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error retrieving data attributes: {str(e)}")


@api_router.post("/api/session/clear")
async def clear_session_data():
    """Clear all data from the current session"""
    try:
        # This would clear the global current_gdf variable
        # For now, we'll return a message since the global variable handling
        # would need to be implemented in the map.py module
        return {
            "success": True,
            "message": "Session data cleared",
            "cleared_items": ["geodataframe", "selections", "drawings"]
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error clearing session data: {str(e)}")


# ============================================================================
# Drawn Polygons Endpoints
# ============================================================================

@api_router.get("/api/drawn-polygons")
async def get_drawn_polygons():
    """Get all drawn polygons from the drawings directory"""
    try:
        drawings_dir = "drawn_polygons"
        if not os.path.exists(drawings_dir):
            return {
                "success": True,
                "drawings": [],
                "count": 0,
                "message": "No drawings directory found"
            }

        drawing_files = []
        for filename in os.listdir(drawings_dir):
            if filename.endswith('.json'):
                filepath = os.path.join(drawings_dir, filename)
                try:
                    with open(filepath, 'r', encoding='utf-8') as f:
                        drawing_data = json.load(f)
                        drawing_files.append({
                            "filename": filename,
                            "filepath": filepath,
                            "created": os.path.getctime(filepath),
                            "size": os.path.getsize(filepath),
                            "feature_count": len(drawing_data.get("features", [])) if isinstance(drawing_data, dict) else 0
                        })
                except Exception as e:
                    logger.error(f"Error reading drawing file {filename}: {e}")

        # Sort by creation time, newest first
        drawing_files.sort(key=lambda x: x["created"], reverse=True)

        return {
            "success": True,
            "drawings": drawing_files,
            "count": len(drawing_files)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error retrieving drawn polygons: {str(e)}")


@api_router.get("/api/drawn-polygons/{filename}")
async def get_drawn_polygon_file(filename: str):
    """Get a specific drawn polygon file"""
    try:
        # The route reads a server-side file by name; reject path components
        # before joining it to the drawings directory.
        requested_name = Path(filename)
        if requested_name.name != filename or requested_name.suffix.lower() not in {".json", ".geojson"}:
            raise HTTPException(status_code=400, detail="Invalid drawing filename")

        drawings_dir = "drawn_polygons"
        filepath = os.path.join(drawings_dir, requested_name.name)

        if not os.path.exists(filepath):
            raise HTTPException(status_code=404, detail=f"Drawing file {filename} not found")

        with open(filepath, 'r', encoding='utf-8') as f:
            drawing_data = json.load(f)

        return {
            "success": True,
            "filename": filename,
            "data": drawing_data,
            "feature_count": len(drawing_data.get("features", [])) if isinstance(drawing_data, dict) else 0,
            "file_size": os.path.getsize(filepath),
            "created": os.path.getctime(filepath)
        }
    except json.JSONDecodeError as e:
        raise HTTPException(status_code=400, detail=f"Invalid JSON in drawing file: {str(e)}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error retrieving drawing file: {str(e)}")


@api_router.post("/check-file-availability/")
async def check_file_availability(force_refresh: bool = False):
    """
    Check availability of cadastral files and cache status codes.

    Args:
        force_refresh: If True, bypass cache and check all files fresh
    """
    try:
        # Load cadastral structure - check multiple possible locations
        possible_paths = [
            # Project root data directory (most common)
            os.path.join(os.path.dirname(__file__), "..", "..", "data", "cadastral_structure.json"),
            # Inside land_registry package
            os.path.join(os.path.dirname(__file__), "..", "data", "cadastral_structure.json"),
            # Current working directory
            os.path.join(os.getcwd(), "data", "cadastral_structure.json"),
        ]
        
        cadastral_file = None
        for path in possible_paths:
            normalized_path = os.path.normpath(path)
            if os.path.exists(normalized_path):
                cadastral_file = normalized_path
                break
        
        if cadastral_file is None:
            logger.error(f"Cadastral structure file not found in paths: {possible_paths}")
            raise HTTPException(status_code=404, detail="Cadastral structure file not found")

        with open(cadastral_file, 'r', encoding='utf-8') as f:
            cadastral_data = json.load(f)

        # Collect all file paths to check
        all_file_paths = []
        file_metadata = {}  # Store region/province/municipality info for each file

        for region_name, region_data in cadastral_data.items():
            for province_code, province_data in region_data.items():
                for municipality_key, municipality_data in province_data.items():
                    if isinstance(municipality_data, dict):
                        files = municipality_data.get('files', [])
                        for file_name in files:
                            s3_key = f"ITALIA/{region_name}/{province_code}/{municipality_key}/{file_name}"
                            all_file_paths.append(s3_key)
                            file_metadata[s3_key] = {
                                "region": region_name,
                                "province": province_code,
                                "municipality": municipality_key,
                                "filename": file_name
                            }

        # Get cached status codes if not forcing refresh
        cached_statuses = {}
        files_to_check = all_file_paths

        if not force_refresh:
            cached_statuses = file_availability_db.get_file_status_batch(all_file_paths, max_age_hours=24)
            files_to_check = [path for path in all_file_paths if path not in cached_statuses]

        # Check remaining files via HTTP HEAD requests using httpx (already in dependencies)
        new_statuses = {}
        if files_to_check:
            import asyncio
            import httpx

            async def check_file_exists(client: httpx.AsyncClient, s3_key: str):
                """Check if file exists via HTTP HEAD request"""
                url = f"https://catasto-2025.s3.amazonaws.com/{s3_key}"
                try:
                    response = await client.head(url, timeout=10.0)
                    return s3_key, response.status_code
                except Exception:
                    return s3_key, 500  # Mark as error if request fails

            # Check files in batches to avoid overwhelming the server
            batch_size = 50
            batches = [files_to_check[i:i + batch_size] for i in range(0, len(files_to_check), batch_size)]

            for batch in batches:
                async with httpx.AsyncClient() as client:
                    tasks = [check_file_exists(client, s3_key) for s3_key in batch]
                    batch_results = await asyncio.gather(*tasks)

                    for s3_key, status_code in batch_results:
                        new_statuses[s3_key] = status_code

                # Small delay between batches to be respectful
                await asyncio.sleep(0.1)

            # Cache the new status codes
            if new_statuses:
                file_availability_db.set_file_status_batch(new_statuses)

        # Combine cached and new statuses
        all_statuses = {**cached_statuses, **new_statuses}

        # Calculate statistics
        total_files = len(all_file_paths)
        available_files = sum(1 for status in all_statuses.values() if status == 200)
        missing_files = sum(1 for status in all_statuses.values() if status == 404)
        error_files = sum(1 for status in all_statuses.values() if status not in [200, 404])

        # Get cache statistics
        cache_stats = file_availability_db.get_stats()

        return {
            "success": True,
            "total_files": total_files,
            "available_files": available_files,
            "missing_files": missing_files,
            "error_files": error_files,
            "files_checked": len(files_to_check),
            "files_cached": len(cached_statuses),
            "cache_stats": cache_stats,
            "force_refresh": force_refresh
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error checking file availability: {str(e)}")


@api_router.get("/file-availability-stats/")
async def get_file_availability_stats():
    """Get file availability statistics from cache."""
    try:
        cache_stats = file_availability_db.get_stats()
        return {
            "success": True,
            "cache_stats": cache_stats
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error getting file availability stats: {str(e)}")


@api_router.delete("/file-availability-cache/")
async def clear_file_availability_cache():
    """Clear the file availability cache."""
    try:
        file_availability_db.clear_cache()
        return {
            "success": True,
            "message": "File availability cache cleared"
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error clearing cache: {str(e)}")


@api_router.post("/filters")
def set_filters(body: FilterBody):
    STATE.set_filters(region=body.region, province=body.province)
    return {"ok": True, "region": STATE.region, "province": STATE.province}


@api_router.get("/selection")
def get_selection():
    return {"selection": STATE.get_selection()}


# Drawing Management API Endpoints

class DrawingData(BaseModel):
    geojson: dict
    timestamp: str
    user_id: Optional[str] = None

@api_router.post("/save-drawn-polygons")
async def save_drawn_polygons(
    drawing_data: DrawingData,
    user: Optional[ClerkUser] = Depends(get_current_user_optional)
):
    """Save drawn polygons to a user-specific JSON file"""
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    user_id = user.id

    try:
        # Create user-specific directory
        user_dir = get_user_directory(user_id)
        user_dir.mkdir(parents=True, exist_ok=True)

        # Create filename with timestamp
        timestamp = drawing_data.timestamp.replace(':', '-').replace('.', '-')
        filename = f"drawings_{timestamp}.geojson"
        filepath = user_dir / filename

        # Add user_id to the geojson metadata
        geojson_with_metadata = {
            **drawing_data.geojson,
            "metadata": {
                "user_id": user_id,
                "timestamp": drawing_data.timestamp,
                "saved_at": timestamp
            }
        }

        # Save GeoJSON data
        with open(filepath, 'w') as f:
            json.dump(geojson_with_metadata, f, indent=2)

        # Also save as latest.geojson for easy loading
        latest_filepath = user_dir / "latest.geojson"
        with open(latest_filepath, 'w') as f:
            json.dump(geojson_with_metadata, f, indent=2)

        return {
            "success": True,
            "message": f"Saved {len(drawing_data.geojson.get('features', []))} drawings",
            "filename": filename
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save drawings: {str(e)}")

@api_router.get("/load-drawn-polygons")
async def load_drawn_polygons(user: Optional[ClerkUser] = Depends(get_current_user_optional)):
    """Load the most recently saved drawn polygons for authenticated user"""
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    user_id = user.id

    try:
        # Try to load from user-specific directory
        user_dir = get_user_directory(user_id)
        latest_filepath = user_dir / "latest.geojson"

        if latest_filepath.exists():
            with open(latest_filepath, 'r') as f:
                geojson_data = json.load(f)

            # Remove metadata from response for cleaner frontend handling
            if "metadata" in geojson_data:
                del geojson_data["metadata"]

            return {
                "success": True,
                "geojson": geojson_data,
                "message": f"Loaded {len(geojson_data.get('features', []))} drawings"
            }
        else:
            return {
                "success": False,
                "message": "No saved drawings found"
            }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load drawings: {str(e)}")

@api_router.get("/list-drawn-polygons")
async def list_drawn_polygons():
    """List all available saved drawing files"""
    try:
        drawings_dir = Path("drawn_polygons")

        if not drawings_dir.exists():
            return {"success": True, "files": []}

        files = []
        for filepath in drawings_dir.glob("drawings_*.geojson"):
            try:
                with open(filepath, 'r') as f:
                    data = json.load(f)
                    files.append({
                        "filename": filepath.name,
                        "created": filepath.stat().st_mtime,
                        "feature_count": len(data.get('features', []))
                    })
            except Exception as e:
                logger.error(f"Error reading {filepath}: {e}")
                continue

        # Sort by creation time, newest first
        files.sort(key=lambda x: x['created'], reverse=True)

        return {"success": True, "files": files}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list drawings: {str(e)}")

@api_router.delete("/clear-drawn-polygons")
async def clear_drawn_polygons():
    """Delete all saved drawing files"""
    try:
        drawings_dir = Path("drawn_polygons")

        if not drawings_dir.exists():
            return {"success": True, "message": "No drawings to clear"}

        deleted_count = 0
        for filepath in drawings_dir.glob("*.geojson"):
            filepath.unlink()
            deleted_count += 1

        return {
            "success": True,
            "message": f"Cleared {deleted_count} drawing files"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to clear drawings: {str(e)}")


# ============================================================================
# Zone Management Endpoints (database-backed CRUD)
# ============================================================================

from land_registry.models import (
    ZoneCreateRequest, ZoneUpdateRequest, ZoneBulkVisibilityRequest,
    MicrozoneBulkVisibilityRequest, MicrozoneCreateRequest, MicrozoneUpdateRequest
)
from land_registry.sqlite_db import get_sqlite_db
from land_registry.zone_rules import (
    MICROZONE_WARNING_THRESHOLD_KM2,
    area_sqm_to_km2,
    geometry_metrics_from_geojson,
    is_large_microzone,
)


DEFAULT_SAVED_PARCEL_STATUS_VOCABULARY: list[dict[str, Any]] = [
    {"value": "new", "label": "New", "category": "initial", "is_initial": True, "is_active": True},
    {"value": "researching", "label": "Researching", "category": "active", "is_active": True},
    {"value": "contacted", "label": "Contacted", "category": "active", "is_active": True},
    {"value": "discarded", "label": "Discarded", "category": "terminal", "is_active": False},
    {"value": "archived", "label": "Archived", "category": "terminal", "is_active": False},
]


def _saved_parcel_status_vocabulary() -> list[dict[str, Any]]:
    """Return the product-configured shortlist lifecycle vocabulary."""
    configured = os.getenv("SAVED_PARCEL_STATUS_VOCABULARY_JSON")
    if configured:
        try:
            values = json.loads(configured)
            if isinstance(values, list) and values:
                return [item for item in values if isinstance(item, dict) and item.get("value")]
        except json.JSONDecodeError:
            logger.warning("Invalid SAVED_PARCEL_STATUS_VOCABULARY_JSON; using defaults")
    return DEFAULT_SAVED_PARCEL_STATUS_VOCABULARY


def _saved_parcel_initial_status() -> str:
    for status in _saved_parcel_status_vocabulary():
        if status.get("is_initial"):
            return str(status["value"])
    return str(_saved_parcel_status_vocabulary()[0]["value"])


def _ensure_saved_parcel_status(value: Optional[str]) -> str:
    status = (value or _saved_parcel_initial_status()).strip()
    allowed = {str(item["value"]) for item in _saved_parcel_status_vocabulary()}
    if status not in allowed:
        raise HTTPException(status_code=422, detail=f"Unknown saved-parcel status: {status}")
    return status


def _saved_parcel_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            parsed = []
        value = parsed
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if str(item).strip()]


def _saved_parcel_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    vocabulary = _saved_parcel_status_vocabulary()
    active_statuses = {str(item["value"]) for item in vocabulary if item.get("is_active", True)}
    by_status = {str(item["value"]): 0 for item in vocabulary}
    for item in items:
        status = str(item.get("status") or _saved_parcel_initial_status())
        by_status[status] = by_status.get(status, 0) + 1
    return {
        "total": len(items),
        "by_status": by_status,
        "active_total": sum(count for status, count in by_status.items() if status in active_statuses),
        "favorites_total": sum(1 for item in items if item.get("is_favorite")),
    }


def _geometry_centroid_lat_lng(geometry: Any) -> Optional[tuple[float, float]]:
    if not geometry:
        return None
    try:
        geom_type = geometry.get("type")
        coords = geometry.get("coordinates")
        if geom_type == "Point" and isinstance(coords, list) and len(coords) >= 2:
            return float(coords[1]), float(coords[0])
        from shapely.geometry import shape

        centroid = shape(geometry).centroid
        if centroid.is_empty:
            return None
        return float(centroid.y), float(centroid.x)
    except Exception:
        return None


def _project_geometry_to_local_meters(geometry: Any):
    """Project a GeoJSON geometry to a local distance-preserving CRS."""
    if not isinstance(geometry, dict):
        return None
    center = _geometry_centroid_lat_lng(geometry)
    if center is None:
        return None
    lat, lng = center
    try:
        from pyproj import CRS, Transformer
        from shapely.geometry import shape
        from shapely.ops import transform

        local_crs = CRS.from_proj4(
            f"+proj=aeqd +lat_0={lat:.8f} +lon_0={lng:.8f} +datum=WGS84 +units=m +no_defs"
        )
        transformer = Transformer.from_crs("EPSG:4326", local_crs, always_xy=True)
        projected = transform(transformer.transform, shape(geometry))
        if projected.is_empty:
            return None
        return projected, transformer, lat, lng
    except Exception:
        logger.debug("Unable to project saved parcel for distance checks", exc_info=True)
        return None


def _firms_observation_time(detection: dict[str, Any]) -> Optional[str]:
    """Return a FIRMS acquisition timestamp in UTC when the row provides one."""
    raw_timestamp = detection.get("observed_at") or detection.get("timestamp")
    if raw_timestamp:
        try:
            parsed = datetime.fromisoformat(str(raw_timestamp).replace("Z", "+00:00"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        except ValueError:
            pass

    acquisition_date = str(detection.get("acq_date") or "").strip()
    acquisition_time = "".join(
        character for character in str(detection.get("acq_time") or "") if character.isdigit()
    )
    if not acquisition_date or not acquisition_time:
        return None
    try:
        if len(acquisition_time) <= 4:
            parsed = datetime.strptime(
                f"{acquisition_date}{acquisition_time.zfill(4)}", "%Y-%m-%d%H%M"
            )
        else:
            parsed = datetime.strptime(
                f"{acquisition_date}{acquisition_time.zfill(6)}", "%Y-%m-%d%H%M%S"
            )
        return parsed.replace(tzinfo=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    except ValueError:
        return None


def _feed_issue_time(payload: Optional[dict[str, Any]]) -> Optional[str]:
    if not payload:
        return None
    for key in (
        "feed_refreshed_at",
        "last_refreshed_at",
        "refreshed_at",
        "source_refreshed_at",
        "feed_updated_at",
        "source_updated_at",
        "updated_at",
        "fetched_at",
        "generated_at",
        "issued_at",
        "published_at",
        "stamp",
        "name",
    ):
        value = payload.get(key)
        if value:
            return str(value)
    detections = payload.get("detections")
    if detections:
        first = detections[0]
        return str(first.get("observed_at") or first.get("timestamp") or first.get("acq_date") or "")
    return None


def _criticality_rank(properties: dict[str, Any]) -> int:
    text = " ".join(
        str(properties.get(key) or "")
        for key in (
            "Rappresentata nella mappa",
            "Per rischio idraulico",
            "Per rischio temporali",
            "Per rischio idrogeologico",
        )
    ).upper()
    if "ROSSA" in text:
        return 4
    if "ARANCIONE" in text:
        return 3
    if "GIALLA" in text:
        return 2
    return 0


def _criticality_severity(properties: dict[str, Any]) -> str:
    return {4: "red", 3: "orange", 2: "yellow"}.get(_criticality_rank(properties), "unknown")


def _alert_timestamp_is_fresh(value: Any, *, max_age_hours: float) -> bool:
    if not value:
        return False
    raw = str(value).strip()
    match = re.search(r"(20\d{2}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}))?", raw)
    if match:
        raw = f"{match.group(1)}T{match.group(2) or '00:00'}:00+00:00"
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)
        return -timedelta(hours=1) <= age <= timedelta(hours=max_age_hours)
    except (TypeError, ValueError):
        return False


def _topojson_arc_points(topology: dict[str, Any], arc_index: int) -> list[list[float]]:
    arcs = topology.get("arcs") or []
    index = ~arc_index if arc_index < 0 else arc_index
    if index < 0 or index >= len(arcs):
        return []
    points = arcs[index]
    transform = topology.get("transform") or {}
    scale = transform.get("scale")
    translate = transform.get("translate")
    decoded: list[list[float]] = []
    x = y = 0.0
    for point in points:
        if not isinstance(point, list) or len(point) < 2:
            continue
        if scale and translate:
            x += float(point[0])
            y += float(point[1])
            decoded.append([x * float(scale[0]) + float(translate[0]), y * float(scale[1]) + float(translate[1])])
        else:
            decoded.append([float(point[0]), float(point[1])])
    if arc_index < 0:
        decoded.reverse()
    return decoded


def _topojson_join_arcs(topology: dict[str, Any], arc_indexes: list[int]) -> list[list[float]]:
    coords: list[list[float]] = []
    for arc_index in arc_indexes:
        points = _topojson_arc_points(topology, arc_index)
        if coords and points and coords[-1] == points[0]:
            points = points[1:]
        coords.extend(points)
    return coords


def _topojson_geometry_to_geojson(topology: dict[str, Any], geometry: dict[str, Any]) -> Optional[dict[str, Any]]:
    geom_type = geometry.get("type")
    if geom_type == "Polygon":
        return {
            "type": "Polygon",
            "coordinates": [
                _topojson_join_arcs(topology, ring)
                for ring in geometry.get("arcs", [])
                if isinstance(ring, list)
            ],
        }
    if geom_type == "MultiPolygon":
        return {
            "type": "MultiPolygon",
            "coordinates": [
                [
                    _topojson_join_arcs(topology, ring)
                    for ring in polygon
                    if isinstance(ring, list)
                ]
                for polygon in geometry.get("arcs", [])
                if isinstance(polygon, list)
            ],
        }
    if geom_type in {"Point", "MultiPoint", "LineString", "MultiLineString"}:
        return {"type": geom_type, "coordinates": geometry.get("coordinates")}
    return None


def _topojson_features(topology: dict[str, Any]) -> list[dict[str, Any]]:
    if not topology or not topology.get("objects"):
        return []
    features: list[dict[str, Any]] = []
    objects = topology.get("objects") or {}
    for obj in objects.values():
        geometries = obj.get("geometries", []) if obj.get("type") == "GeometryCollection" else [obj]
        for geometry in geometries:
            geojson = _topojson_geometry_to_geojson(topology, geometry)
            if geojson:
                features.append({"geometry": geojson, "properties": geometry.get("properties") or {}})
    return features


def _active_bulletin_hazards(
    geometry: dict[str, Any], bulletin: Optional[dict[str, Any]] = None
) -> list[dict[str, Any]]:
    if bulletin is None:
        bulletin = stats_service.get_criticality_bulletin()
    topology = bulletin and bulletin.get("today_zones")
    if not topology:
        return []
    try:
        from shapely.geometry import shape

        parcel_geom = shape(geometry)
        hazards: list[dict[str, Any]] = []
        for feature in _topojson_features(topology):
            properties = feature.get("properties") or {}
            rank = _criticality_rank(properties)
            if rank < 2:
                continue
            zone_geom = shape(feature["geometry"])
            if parcel_geom.intersects(zone_geom):
                hazards.append({
                    "type": "dpc_criticality",
                    "label": properties.get("Rappresentata nella mappa") or "DPC active criticality warning",
                    "zone": properties.get("Nome zona"),
                    "issue_time": _feed_issue_time(bulletin),
                    "severity": _criticality_severity(properties),
                    "source_event_id": "|".join(str(item or "") for item in (
                        properties.get("Codice zona"),
                        properties.get("Nome zona"), properties.get("Rappresentata nella mappa"),
                    )),
                    "source_fresh": _alert_timestamp_is_fresh(_feed_issue_time(bulletin), max_age_hours=48),
                    "source_coverage": bulletin.get("source_coverage") or bulletin.get("coverage_status"),
                    "source_record_url": bulletin.get("source_url"),
                    "source": bulletin.get("source"),
                })
        return hazards
    except Exception:
        logger.debug("Unable to evaluate DPC bulletin hazard for saved parcel", exc_info=True)
    return []


def _active_bulletin_hazard(geometry: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Return the first active bulletin match for the shortlist summary."""
    hazards = _active_bulletin_hazards(geometry)
    return hazards[0] if hazards else None


async def _saved_parcel_active_hazards(
    row: Dict[str, Any], *, bulletin: Optional[dict[str, Any]] = None,
    include_all_fires: bool = False, include_source_status: bool = False,
) -> list[dict[str, Any]]:
    """Return active DPC matches and nearest FIRMS match (or all for alerts)."""
    geometry = row.get("geometry")
    if isinstance(geometry, str):
        try:
            geometry = json.loads(geometry)
        except json.JSONDecodeError:
            geometry = None
    hazards: list[dict[str, Any]] = []
    if geometry:
        hazards.extend(await asyncio.to_thread(_active_bulletin_hazards, geometry, bulletin))
    if include_source_status:
        issue_time = _feed_issue_time(bulletin) if isinstance(bulletin, dict) else None
        bulletin_fresh = (
            False if isinstance(bulletin, dict) and bulletin.get("stale") is True
            else _alert_timestamp_is_fresh(issue_time, max_age_hours=48) if issue_time
            else None
        )
        hazards.append({
            "type": "source_status",
            "source": "dpc",
            "source_event_id": f"status:{row.get('id')}",
            "severity": "none",
            "issue_time": issue_time,
            "source_fresh": bulletin_fresh,
            "source_coverage": (
                bulletin.get("source_coverage") or bulletin.get("coverage_status") or "unknown"
                if isinstance(bulletin, dict) else "unknown"
            ),
            "source_status_only": True,
        })
    projected = _project_geometry_to_local_meters(geometry)
    if not projected:
        return hazards
    parcel_metric, transformer, lat, lng = projected
    try:
        radius_km = float(os.getenv("LAND_REGISTRY_FIRMS_ALERT_RADIUS_KM", "25"))
    except ValueError:
        radius_km = 25.0
    radius_km = min(100.0, max(1.0, radius_km))
    radius_m = radius_km * 1000.0
    from shapely.geometry import Point

    # Query a square large enough to include a 25 km buffer around the parcel,
    # then apply the exact distance check below. The extra kilometre covers
    # the geographic bounding-box approximation used by the FIRMS adapter.
    extent_m = parcel_metric.hausdorff_distance(Point(0, 0))
    query_radius_km = min(500.0, radius_km + 1.0 + extent_m / 1000.0)
    fires = await asyncio.to_thread(stats_service.get_active_fires, query_radius_km, lat, lng)
    detections = fires.get("detections") if isinstance(fires, dict) else None
    if include_source_status and isinstance(fires, dict):
        hazards.append({
            "type": "source_status",
            "source": "firms",
            "source_event_id": f"status:{row.get('id')}",
            "severity": "none",
            "observed_at": fires.get("fetched_at") or fires.get("retrieved_at"),
            "source_fresh": fires.get("source_fresh") if isinstance(fires.get("source_fresh"), bool) else None,
            "source_coverage": fires.get("source_coverage") or fires.get("coverage_status") or "unknown",
            "source_status_only": True,
        })
    if not detections:
        return hazards

    matched: list[tuple[float, dict[str, Any]]] = []
    for detection in detections:
        try:
            point_lat = float(detection.get("latitude"))
            point_lng = float(detection.get("longitude"))
            x, y = transformer.transform(point_lng, point_lat)
            distance_m = float(parcel_metric.distance(Point(x, y)))
        except (AttributeError, TypeError, ValueError):
            continue
        if distance_m <= radius_m:
            matched.append((distance_m, detection))
    if matched:
        selected = (
            sorted(matched, key=lambda item: item[0])
            if include_all_fires
            else [min(matched, key=lambda item: item[0])]
        )
        for distance_m, detection in selected:
            observed_at = _firms_observation_time(detection)
            latitude = float(detection.get("latitude"))
            longitude = float(detection.get("longitude"))
            hazards.append({
                "type": "firms_fire",
                "label": "Active FIRMS fire detection",
                "count": len(matched),
                "distance_km": round(distance_m / 1000.0, 2),
                "radius_km": radius_m / 1000.0,
                "match_method": "parcel_geometry_distance",
                "observed_at": observed_at,
                "coordinates": {"latitude": latitude, "longitude": longitude},
                "source_event_id": "|".join(str(item or "") for item in (
                    observed_at,
                    round(latitude, 5),
                    round(longitude, 5),
                    detection.get("satellite") or detection.get("instrument"),
                )),
                "severity": "fire",
                "source_fresh": _alert_timestamp_is_fresh(observed_at, max_age_hours=48),
                "source_coverage": fires.get("source_coverage") or fires.get("coverage_status"),
                "source_record_url": detection.get("source_url") or fires.get("source_url"),
                "source": fires.get("source"),
            })
    return hazards


async def _saved_parcel_active_hazard(row: Dict[str, Any]) -> Optional[dict[str, Any]]:
    """Compatibility summary for callers that display one active hazard."""
    hazards = await _saved_parcel_active_hazards(row)
    return hazards[0] if hazards else None


def _saved_parcel_row_to_response(row: Dict[str, Any]) -> Dict[str, Any]:
    """Convert a persistence row into the stable saved-parcel contract."""
    geometry = row.get("geometry")
    if isinstance(geometry, str):
        try:
            geometry = json.loads(geometry)
        except json.JSONDecodeError:
            geometry = None
    alert_status = row.get("hazard_alert_status")
    if isinstance(alert_status, str):
        try:
            alert_status = json.loads(alert_status)
        except json.JSONDecodeError:
            alert_status = None
    if not isinstance(alert_status, dict):
        alert_status = {}

    def _contract_timestamp(value: Any) -> Optional[str]:
        if value is None:
            return None
        try:
            if isinstance(value, datetime):
                parsed = value
            else:
                parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00").replace(" ", "T"))
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                # SQLite CURRENT_TIMESTAMP is UTC but has no offset.
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except (TypeError, ValueError):
            return str(value)

    return {
        "id": row["id"],
        "source": row.get("source", "cadastral"),
        "source_key": row.get("source_key"),
        "national_reference": row.get("national_reference"),
        "parcel_identity_id": row.get("parcel_identity_id"),
        "parcel_version_id": row.get("parcel_version_id"),
        "dataset_version": row.get("dataset_version"),
        "label": row.get("label"),
        "notes": row.get("notes"),
        "status": row.get("status") or _saved_parcel_initial_status(),
        "priority": row.get("priority"),
        "tags": _saved_parcel_tags(row.get("tags")),
        # SQLite stores 0/1, PostgreSQL a boolean; legacy rows may be NULL.
        "is_favorite": bool(row.get("is_favorite")),
        "hazard_alerts_opt_in": bool(row.get("hazard_alerts_opt_in")),
        "hazard_alert_status": alert_status,
        "active_hazard": row.get("active_hazard"),
        "last_hazard_alert": row.get("last_hazard_alert"),
        "geometry": geometry,
        "created_at": _contract_timestamp(row.get("created_at")),
        "updated_at": _contract_timestamp(row.get("updated_at")),
    }


def _saved_parcel_payload(request: SavedParcelCreateRequest) -> Dict[str, Any]:
    """Resolve stable IDs while retaining the original cadastral reference."""
    source_key = request.source_key
    if source_key is not None:
        try:
            source_key = canonical_source_key(request.source, source_key)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if source_key is None and request.national_reference is not None:
        source_key = build_source_key(request.source, request.national_reference)

    identity_id = request.parcel_identity_id
    if identity_id is None:
        # The request validator permits a pre-resolved identity without a
        # source reference. For new identities, the source-qualified key is
        # mandatory and is derived from the opaque national reference.
        if source_key is None:
            raise HTTPException(status_code=422, detail="source_key or national_reference is required for a new parcel")
        identity_id = parcel_identity_id(source_key)
    elif source_key is not None and parcel_identity_id(source_key) != identity_id:
        raise HTTPException(
            status_code=422,
            detail="parcel_identity_id does not match source_key",
        )
    if source_key is None:
        source_key = f"{request.source.strip().upper()}|IDENTITY={identity_id}"
    version_id = request.parcel_version_id
    if request.dataset_version:
        expected_version_id = parcel_version_id(identity_id, request.dataset_version)
        if version_id is not None and version_id != expected_version_id:
            raise HTTPException(
                status_code=422,
                detail="parcel_version_id does not match parcel_identity_id and dataset_version",
            )
        version_id = expected_version_id

    return {
        "source": request.source,
        "source_key": source_key,
        "national_reference": request.national_reference,
        "parcel_identity_id": str(identity_id),
        "parcel_version_id": str(version_id) if version_id else None,
        "dataset_version": request.dataset_version,
        "label": request.label,
        "notes": request.notes,
        "status": _ensure_saved_parcel_status(request.status),
        "priority": request.priority,
        "tags": request.tags or [],
        "is_favorite": bool(request.is_favorite),
        "hazard_alerts_opt_in": bool(request.hazard_alerts_opt_in),
        "geometry": request.geometry,
    }


def _saved_parcels_use_postgres() -> bool:
    """Use PostgreSQL only when the existing deployment explicitly enables it."""
    return bool(app_db_settings.use_neon and app_db_settings.database_url)


def _saved_parcel_store_unavailable(exc: Exception) -> HTTPException:
    logger.error("Saved-parcel store unavailable", exc_info=True)
    return HTTPException(
        status_code=503,
        detail={"code": "saved_parcel_store_unavailable", "message": "Saved parcel storage is unavailable"},
    )


async def _saved_parcel_rows(user_id: str) -> list[Dict[str, Any]]:
    try:
        if _saved_parcels_use_postgres():
            return await get_async_db().get_saved_parcels(user_id)
        return await asyncio.to_thread(get_sqlite_db().get_saved_parcels, user_id)
    except Exception as exc:
        raise _saved_parcel_store_unavailable(exc) from exc


async def _saved_parcel_latest_alerts(user_id: str, rows: list[Dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """Fetch one recent persisted alert per parcel, scoped to its owner."""
    if not rows or not _saved_parcels_use_postgres():
        return {}
    ids = [int(row["id"]) for row in rows if row.get("id") is not None]
    if not ids:
        return {}
    try:
        alerts = await get_async_db().fetch(
            """SELECT DISTINCT ON (saved_parcel_id)
                      saved_parcel_id, source, severity, observed_at, created_at,
                      status, resolved_at, payload
               FROM parcel_hazard_alert_events
               WHERE owner_user_id = $1 AND saved_parcel_id = ANY($2::bigint[])
                 AND (status <> 'resolved'
                      OR resolved_at > CURRENT_TIMESTAMP - INTERVAL '90 days')
               ORDER BY saved_parcel_id, created_at DESC, id DESC""",
            str(user_id),
            ids,
        )
    except Exception as exc:
        raise _saved_parcel_store_unavailable(exc) from exc

    result: dict[int, dict[str, Any]] = {}
    for raw in alerts:
        alert = dict(raw)
        payload = alert.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = {}
        payload = payload if isinstance(payload, dict) else {}
        result[int(alert["saved_parcel_id"])] = {
            "source": alert.get("source"),
            "severity": alert.get("severity"),
            "status": alert.get("status") or "active",
            "observed_at": alert.get("observed_at"),
            "created_at": alert.get("created_at"),
            "resolved_at": alert.get("resolved_at"),
            "source_record_url": payload.get("source_record_url"),
        }
    return result


async def _saved_parcel_attach_latest_alert(user_id: str, row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    alerts = await _saved_parcel_latest_alerts(user_id, [row])
    enriched = dict(row)
    enriched["last_hazard_alert"] = alerts.get(int(row["id"]))
    return enriched


async def _saved_parcel_response_items(rows: list[Dict[str, Any]], active_hazard_only: bool = False) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    user_id = str(rows[0].get("user_id") or "") if rows else ""
    latest_alerts = await _saved_parcel_latest_alerts(user_id, rows) if user_id else {}
    for row in rows:
        enriched = dict(row)
        if enriched.get("id") is not None:
            enriched["last_hazard_alert"] = latest_alerts.get(int(enriched["id"]))
        if active_hazard_only:
            hazard = await _saved_parcel_active_hazard(enriched)
            if not hazard:
                continue
            enriched["active_hazard"] = hazard
        items.append(_saved_parcel_row_to_response(enriched))
    return items


async def _saved_parcel_row(saved_parcel_id: int, user_id: str) -> Optional[Dict[str, Any]]:
    try:
        if _saved_parcels_use_postgres():
            return await get_async_db().get_saved_parcel(saved_parcel_id, user_id)
        return await asyncio.to_thread(get_sqlite_db().get_saved_parcel, saved_parcel_id, user_id)
    except Exception as exc:
        raise _saved_parcel_store_unavailable(exc) from exc


@api_router.get(
    "/saved-parcels",
    response_model=SavedParcelCollectionResponse,
    responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def list_saved_parcels(
    active_hazard: bool = Query(
        False,
        description=(
            "Return only entries whose parcel geometry intersects an active DPC criticality zone or lies within "
            "25 km of an active FIRMS fire detection. FIRMS results report nearest distance and acquisition time."
        ),
    ),
    user: ClerkUser = Depends(get_current_user),
):
    """List the authenticated user's parcel references and observed versions."""
    rows = await _saved_parcel_rows(user.id)
    items = await _saved_parcel_response_items(rows, active_hazard_only=active_hazard)
    return {
        "success": True,
        "total": len(items),
        "items": items,
        "status_vocabulary": _saved_parcel_status_vocabulary(),
        "summary": _saved_parcel_summary(items),
    }


@api_router.post(
    "/saved-parcels",
    response_model=SavedParcelResponse,
    status_code=201,
    responses={
        401: {"model": ErrorResponse},
        409: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
async def create_saved_parcel(
    request: SavedParcelCreateRequest,
    user: ClerkUser = Depends(get_current_user),
):
    """Save a parcel using stable identity/version fields, never a feature ID."""
    if request.hazard_alerts_opt_in and not PARCEL_ALERTS_ENABLED:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "parcel_alerts_disabled",
                "message": "Saved-parcel alerts are paused until the configured backup and restore lifecycle is verified",
            },
        )
    if request.hazard_alerts_opt_in and not _saved_parcels_use_postgres():
        raise HTTPException(
            status_code=503,
            detail={
                "code": "parcel_alerts_require_postgres",
                "message": "Saved-parcel alerts require the configured PostgreSQL store",
            },
        )
    payload = _saved_parcel_payload(request)
    try:
        if _saved_parcels_use_postgres():
            saved_id = await get_async_db().save_parcel(user.id, payload)
        else:
            saved_id = await asyncio.to_thread(get_sqlite_db().save_parcel, user.id, payload)
    except Exception as exc:
        if isinstance(exc, sqlite3.IntegrityError) or exc.__class__.__name__ == "UniqueViolationError":
            raise HTTPException(status_code=409, detail="Parcel is already saved for this dataset version") from exc
        raise _saved_parcel_store_unavailable(exc) from exc

    saved = await _saved_parcel_row(saved_id, user.id)
    saved = await _saved_parcel_attach_latest_alert(user.id, saved)
    return _saved_parcel_row_to_response(saved)


@api_router.get(
    "/saved-parcels/{saved_parcel_id}",
    response_model=SavedParcelResponse,
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def get_saved_parcel(saved_parcel_id: int, user: ClerkUser = Depends(get_current_user)):
    """Get one saved parcel while enforcing ownership."""
    saved = await _saved_parcel_row(saved_parcel_id, user.id)
    if not saved:
        raise HTTPException(status_code=404, detail="Saved parcel not found")
    return _saved_parcel_row_to_response(await _saved_parcel_attach_latest_alert(user.id, saved))


@api_router.patch(
    "/saved-parcels/{saved_parcel_id}",
    response_model=SavedParcelResponse,
    responses={
        401: {"model": ErrorResponse},
        404: {"model": ErrorResponse},
        422: {"model": ErrorResponse},
        503: {"model": ErrorResponse},
    },
)
async def update_saved_parcel(
    saved_parcel_id: int,
    request: SavedParcelUpdateRequest,
    user: ClerkUser = Depends(get_current_user),
):
    """Update user metadata or the last observed dataset version."""
    saved = await _saved_parcel_row(saved_parcel_id, user.id)
    if not saved:
        raise HTTPException(status_code=404, detail="Saved parcel not found")

    fields = request.model_dump(exclude_unset=True)
    if fields.get("hazard_alerts_opt_in") is True and not PARCEL_ALERTS_ENABLED:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "parcel_alerts_disabled",
                "message": "Saved-parcel alerts are paused until the configured backup and restore lifecycle is verified",
            },
        )
    if fields.get("hazard_alerts_opt_in") is True and not _saved_parcels_use_postgres():
        raise HTTPException(
            status_code=503,
            detail={
                "code": "parcel_alerts_require_postgres",
                "message": "Saved-parcel alerts require the configured PostgreSQL store",
            },
        )
    if "status" in fields:
        if fields["status"] is None:
            raise HTTPException(status_code=422, detail="Saved-parcel status cannot be null")
        fields["status"] = _ensure_saved_parcel_status(fields["status"])
    if "tags" in fields and fields["tags"] is None:
        fields["tags"] = []
    for name, value in tuple(fields.items()):
        if value is None and name not in {"notes", "priority", "tags"}:
            fields.pop(name)
    if request.dataset_version and saved.get("parcel_identity_id"):
        try:
            fields["parcel_version_id"] = str(
                parcel_version_id(UUID(saved["parcel_identity_id"]), request.dataset_version)
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="Saved parcel has an invalid identity") from exc

    try:
        if _saved_parcels_use_postgres():
            updated = await get_async_db().update_saved_parcel(saved_parcel_id, user.id, **fields)
        else:
            updated = await asyncio.to_thread(get_sqlite_db().update_saved_parcel, saved_parcel_id, user.id, **fields)
    except Exception as exc:
        raise _saved_parcel_store_unavailable(exc) from exc
    if not updated:
        raise HTTPException(status_code=400, detail="No saved-parcel fields to update")
    updated = await _saved_parcel_row(saved_parcel_id, user.id)
    return _saved_parcel_row_to_response(await _saved_parcel_attach_latest_alert(user.id, updated))


@api_router.delete(
    "/saved-parcels/{saved_parcel_id}",
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def delete_saved_parcel(saved_parcel_id: int, user: ClerkUser = Depends(get_current_user)):
    """Delete one saved parcel while enforcing ownership."""
    try:
        if _saved_parcels_use_postgres():
            deleted = await get_async_db().delete_saved_parcel(saved_parcel_id, user.id)
        else:
            deleted = await asyncio.to_thread(get_sqlite_db().delete_saved_parcel, saved_parcel_id, user.id)
    except Exception as exc:
        raise _saved_parcel_store_unavailable(exc) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="Saved parcel not found")
    return {"success": True, "id": saved_parcel_id}


def _zone_row_to_response(row: dict, include_geojson: bool = False) -> dict:
    """Convert a database row to a zone response dict."""
    tags = []
    if row.get('tags'):
        try:
            tags = json.loads(row['tags'])
        except (json.JSONDecodeError, TypeError):
            tags = []

    result = {
        'id': row['id'],
        'name': row.get('name'),
        'description': row.get('description'),
        'polygon_type': row.get('zone_type', row.get('polygon_type', 'polygon')),
        'color': row.get('color', '#3388ff'),
        'area_sqm': row.get('area_sqm'),
        'microzone_count': int(row.get('microzone_count') or 0),
        'centroid_lat': row.get('centroid_lat'),
        'centroid_lng': row.get('centroid_lng'),
        'is_visible': bool(row.get('is_visible', 1)),
        'tags': tags,
        'created_at': row.get('created_at', ''),
        'updated_at': row.get('updated_at', ''),
    }

    if include_geojson:
        try:
            result['geojson'] = json.loads(row['geojson']) if isinstance(row['geojson'], str) else row['geojson']
        except (json.JSONDecodeError, TypeError):
            result['geojson'] = {}

    return result


def _microzone_row_to_response(row: dict, include_geojson: bool = False) -> dict:
    """Convert a database row to a microzone response dict."""
    tags = []
    if row.get('tags'):
        try:
            tags = json.loads(row['tags'])
        except (json.JSONDecodeError, TypeError):
            tags = []

    area_sqm = row.get('area_sqm')
    area_km2 = area_sqm_to_km2(area_sqm)
    result = {
        'id': row['id'],
        'zone_id': row['zone_id'],
        'name': row.get('name'),
        'description': row.get('description'),
        'microzone_type': row.get('microzone_type', 'polygon'),
        'color': row.get('color', '#3388ff'),
        'area_sqm': area_sqm,
        'area_km2': area_km2,
        'is_large_area': is_large_microzone(area_sqm),
        'warning_threshold_km2': MICROZONE_WARNING_THRESHOLD_KM2,
        'centroid_lat': row.get('centroid_lat'),
        'centroid_lng': row.get('centroid_lng'),
        'is_visible': bool(row.get('is_visible', 1)),
        'tags': tags,
        'created_at': row.get('created_at', ''),
        'updated_at': row.get('updated_at', ''),
    }

    if include_geojson:
        try:
            result['geojson'] = json.loads(row['geojson']) if isinstance(row['geojson'], str) else row['geojson']
        except (json.JSONDecodeError, TypeError):
            result['geojson'] = {}

    return result


@api_router.post("/zones/", status_code=201)
async def create_zone(
    request: ZoneCreateRequest,
    user: ClerkUser = Depends(get_current_user)
):
    """Create a new zone from a drawn geometry."""
    try:
        db = get_sqlite_db()

        # Compute area and centroid from geometry
        area_sqm, centroid_lat, centroid_lng = geometry_metrics_from_geojson(request.geojson)

        zone_id = db.create_zone(
            geojson=request.geojson,
            user_id=user.id,
            name=request.name,
            description=request.description,
            zone_type=request.polygon_type,
            area_sqm=area_sqm,
            centroid_lat=centroid_lat,
            centroid_lng=centroid_lng,
            color=request.color,
            tags=request.tags,
        )

        zone = db.get_zone(zone_id, user_id=user.id)
        return {"success": True, "zone": _zone_row_to_response(zone, include_geojson=True)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating zone: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error creating zone: {str(e)}")


@api_router.get("/zones/geojson")
async def get_zones_geojson(
    user: ClerkUser = Depends(get_current_user)
):
    """Get all visible zones as a GeoJSON FeatureCollection for map rendering."""
    try:
        db = get_sqlite_db()
        rows = db.get_zones(user_id=user.id)
        features = []
        for row in rows:
            row_dict = dict(row)
            if not bool(row_dict.get('is_visible', 1)):
                continue
            try:
                geojson = json.loads(row_dict['geojson']) if isinstance(row_dict['geojson'], str) else row_dict['geojson']
                feature = geojson if geojson.get('type') == 'Feature' else {'type': 'Feature', 'geometry': geojson}
                # Inject zone metadata into properties
                props = feature.get('properties', {}) or {}
                props.update({
                    'zone_id': row_dict['id'],
                    'zone_name': row_dict.get('name', ''),
                    'zone_color': row_dict.get('color', '#3388ff'),
                    'zone_type': row_dict.get('zone_type', row_dict.get('polygon_type', 'polygon')),
                })
                feature['properties'] = props
                features.append(feature)
            except (json.JSONDecodeError, TypeError):
                continue

        return {
            "type": "FeatureCollection",
            "features": features
        }

    except Exception as e:
        logger.error(f"Error getting zones GeoJSON: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error getting zones: {str(e)}")


@api_router.get("/zones/")
async def list_zones(
    polygon_type: Optional[str] = None,
    tag: Optional[str] = None,
    user: ClerkUser = Depends(get_current_user)
):
    """List all zones for the authenticated user (without geometry bodies)."""
    try:
        db = get_sqlite_db()
        rows = db.get_zones(user_id=user.id)

        zones = []
        for row in rows:
            zone = _zone_row_to_response(dict(row))
            if polygon_type and polygon_type != zone.get('polygon_type'):
                continue
            # Filter by tag if requested
            if tag and tag not in zone.get('tags', []):
                continue
            zones.append(zone)

        return {"success": True, "zones": zones, "total": len(zones)}

    except Exception as e:
        logger.error(f"Error listing zones: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing zones: {str(e)}")


@api_router.get("/zones/{zone_id}")
async def get_zone(
    zone_id: int,
    user: ClerkUser = Depends(get_current_user)
):
    """Get a single zone with full geometry."""
    db = get_sqlite_db()
    zone = db.get_zone(zone_id, user_id=user.id)
    if not zone:
        raise HTTPException(status_code=404, detail="Zone not found")
    return {"success": True, "zone": _zone_row_to_response(zone, include_geojson=True)}


@api_router.patch("/zones/{zone_id}")
async def update_zone(
    zone_id: int,
    request: ZoneUpdateRequest,
    user: ClerkUser = Depends(get_current_user)
):
    """Update a zone's metadata or geometry."""
    try:
        db = get_sqlite_db()

        # Build update kwargs from non-None fields
        kwargs: Dict[str, Any] = {}
        if request.name is not None:
            kwargs['name'] = request.name
        if request.description is not None:
            kwargs['description'] = request.description
        if request.color is not None:
            kwargs['color'] = request.color
        if request.is_visible is not None:
            kwargs['is_visible'] = request.is_visible
        if request.tags is not None:
            kwargs['tags'] = request.tags

        if request.geojson is not None:
            kwargs['geojson'] = request.geojson
            # Recompute area and centroid
            area_sqm, centroid_lat, centroid_lng = geometry_metrics_from_geojson(request.geojson)
            if area_sqm is not None:
                kwargs['area_sqm'] = area_sqm
            if centroid_lat is not None:
                kwargs['centroid_lat'] = centroid_lat
            if centroid_lng is not None:
                kwargs['centroid_lng'] = centroid_lng

        if not kwargs:
            raise HTTPException(status_code=400, detail="No fields to update")

        updated = db.update_zone(zone_id, user.id, **kwargs)
        if not updated:
            raise HTTPException(status_code=404, detail="Zone not found")

        zone = db.get_zone(zone_id, user_id=user.id)
        return {"success": True, "zone": _zone_row_to_response(zone, include_geojson=True)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating zone: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error updating zone: {str(e)}")


@api_router.delete("/zones/{zone_id}")
async def delete_zone(
    zone_id: int,
    user: ClerkUser = Depends(get_current_user)
):
    """Delete a zone."""
    db = get_sqlite_db()
    deleted = db.delete_zone(zone_id, user_id=user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Zone not found")
    return {"success": True, "message": "Zone deleted"}


@api_router.post("/zones/visibility")
async def bulk_toggle_zone_visibility(
    request: ZoneBulkVisibilityRequest,
    user: ClerkUser = Depends(get_current_user)
):
    """Set visibility for multiple zones at once."""
    try:
        db = get_sqlite_db()
        updated = 0
        for zone_id in request.zone_ids:
            if db.update_zone(zone_id, user.id, is_visible=request.is_visible):
                updated += 1
        return {"success": True, "updated": updated}
    except Exception as e:
        logger.error(f"Error updating zone visibility: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error updating visibility: {str(e)}")


@api_router.post("/microzones/visibility")
async def bulk_toggle_microzone_visibility(
    request: MicrozoneBulkVisibilityRequest,
    user: ClerkUser = Depends(get_current_user)
):
    """Set visibility for microzones, optionally filtered by zone IDs."""
    try:
        db = get_sqlite_db()
        updated = db.update_microzones_visibility(
            user_id=user.id,
            is_visible=request.is_visible,
            zone_ids=request.zone_ids,
        )
        return {"success": True, "updated": updated}
    except Exception as e:
        logger.error(f"Error updating microzone visibility: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error updating visibility: {str(e)}")


@api_router.post("/zones/{zone_id}/microzones/", status_code=201)
async def create_microzone(
    zone_id: int,
    request: MicrozoneCreateRequest,
    user: ClerkUser = Depends(get_current_user)
):
    """Create a microzone inside a zone."""
    try:
        db = get_sqlite_db()
        zone = db.get_zone(zone_id, user_id=user.id)
        if not zone:
            raise HTTPException(status_code=404, detail="Zone not found")

        area_sqm, centroid_lat, centroid_lng = geometry_metrics_from_geojson(request.geojson)

        microzone_id = db.create_microzone(
            zone_id=zone_id,
            geojson=request.geojson,
            user_id=user.id,
            name=request.name,
            description=request.description,
            microzone_type=request.microzone_type,
            area_sqm=area_sqm,
            centroid_lat=centroid_lat,
            centroid_lng=centroid_lng,
            color=request.color,
            tags=request.tags,
        )
        microzone = db.get_microzone(microzone_id, user_id=user.id)
        return {"success": True, "microzone": _microzone_row_to_response(microzone, include_geojson=True)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating microzone: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error creating microzone: {str(e)}")


@api_router.get("/zones/{zone_id}/microzones/")
async def list_microzones(
    zone_id: int,
    include_geojson: bool = False,
    user: ClerkUser = Depends(get_current_user)
):
    """List all microzones for a zone."""
    try:
        db = get_sqlite_db()
        zone = db.get_zone(zone_id, user_id=user.id)
        if not zone:
            raise HTTPException(status_code=404, detail="Zone not found")

        rows = db.get_microzones(zone_id=zone_id, user_id=user.id)
        microzones = [_microzone_row_to_response(dict(row), include_geojson=include_geojson) for row in rows]
        return {"success": True, "microzones": microzones, "total": len(microzones)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing microzones: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error listing microzones: {str(e)}")


@api_router.get("/zones/{zone_id}/microzones/{microzone_id}")
async def get_microzone(
    zone_id: int,
    microzone_id: int,
    user: ClerkUser = Depends(get_current_user)
):
    """Get a single microzone with full geometry."""
    db = get_sqlite_db()
    zone = db.get_zone(zone_id, user_id=user.id)
    if not zone:
        raise HTTPException(status_code=404, detail="Zone not found")

    microzone = db.get_microzone(microzone_id, user_id=user.id)
    if not microzone or microzone.get("zone_id") != zone_id:
        raise HTTPException(status_code=404, detail="Microzone not found")
    return {"success": True, "microzone": _microzone_row_to_response(microzone, include_geojson=True)}


@api_router.patch("/zones/{zone_id}/microzones/{microzone_id}")
async def update_microzone(
    zone_id: int,
    microzone_id: int,
    request: MicrozoneUpdateRequest,
    user: ClerkUser = Depends(get_current_user)
):
    """Update a microzone's metadata or geometry."""
    try:
        db = get_sqlite_db()
        zone = db.get_zone(zone_id, user_id=user.id)
        if not zone:
            raise HTTPException(status_code=404, detail="Zone not found")

        existing = db.get_microzone(microzone_id, user_id=user.id)
        if not existing or existing.get("zone_id") != zone_id:
            raise HTTPException(status_code=404, detail="Microzone not found")

        kwargs: Dict[str, Any] = {}
        if request.name is not None:
            kwargs['name'] = request.name
        if request.description is not None:
            kwargs['description'] = request.description
        if request.color is not None:
            kwargs['color'] = request.color
        if request.is_visible is not None:
            kwargs['is_visible'] = request.is_visible
        if request.tags is not None:
            kwargs['tags'] = request.tags

        if request.geojson is not None:
            kwargs['geojson'] = request.geojson
            area_sqm, centroid_lat, centroid_lng = geometry_metrics_from_geojson(request.geojson)
            if area_sqm is not None:
                kwargs['area_sqm'] = area_sqm
            if centroid_lat is not None:
                kwargs['centroid_lat'] = centroid_lat
            if centroid_lng is not None:
                kwargs['centroid_lng'] = centroid_lng

        if not kwargs:
            raise HTTPException(status_code=400, detail="No fields to update")

        updated = db.update_microzone(microzone_id, user.id, **kwargs)
        if not updated:
            raise HTTPException(status_code=404, detail="Microzone not found")

        microzone = db.get_microzone(microzone_id, user_id=user.id)
        return {"success": True, "microzone": _microzone_row_to_response(microzone, include_geojson=True)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating microzone: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error updating microzone: {str(e)}")


@api_router.delete("/zones/{zone_id}/microzones/{microzone_id}")
async def delete_microzone(
    zone_id: int,
    microzone_id: int,
    user: ClerkUser = Depends(get_current_user)
):
    """Delete a microzone."""
    db = get_sqlite_db()
    zone = db.get_zone(zone_id, user_id=user.id)
    if not zone:
        raise HTTPException(status_code=404, detail="Zone not found")

    microzone = db.get_microzone(microzone_id, user_id=user.id)
    if not microzone or microzone.get("zone_id") != zone_id:
        raise HTTPException(status_code=404, detail="Microzone not found")

    deleted = db.delete_microzone(microzone_id, user_id=user.id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Microzone not found")
    return {"success": True, "message": "Microzone deleted"}


# User preferences, account summaries and data export

def _preference_store_unavailable(exc: Exception) -> HTTPException:
    logger.error("User preference store unavailable", exc_info=True)
    return HTTPException(
        status_code=503,
        detail={"code": "preference_store_unavailable", "message": "Preference storage is unavailable"},
    )


async def _load_user_preferences(user_id: str) -> Dict[str, Any]:
    try:
        if _saved_parcels_use_postgres():
            return await get_async_db().get_user_preferences(user_id)
        return await asyncio.to_thread(get_sqlite_db().get_user_preferences, user_id)
    except Exception as exc:
        raise _preference_store_unavailable(exc) from exc


async def _store_user_preferences(user_id: str, document: Dict[str, Any]) -> None:
    try:
        if _saved_parcels_use_postgres():
            await get_async_db().save_user_preferences(user_id, document)
        else:
            await asyncio.to_thread(get_sqlite_db().save_user_preferences, user_id, document)
    except Exception as exc:
        raise _preference_store_unavailable(exc) from exc


def _coerce_user_preferences(stored: Dict[str, Any]) -> UserPreferences:
    """Read a stored document leniently so one bad legacy value cannot break the page."""
    try:
        return UserPreferences.model_validate(stored or {})
    except ValidationError:
        logger.warning("Ignoring invalid stored user preferences")
        return UserPreferences()


def _reject_unknown_preference_layers(preferences: UserPreferences) -> None:
    unknown = []
    for layer_id in preferences.default_layers:
        try:
            get_map_layer(layer_id)
        except KeyError:
            unknown.append(layer_id)
    if unknown:
        raise HTTPException(
            status_code=422,
            detail={"code": "unknown_map_layer", "message": f"Unknown map layers: {', '.join(sorted(unknown))}"},
        )


async def load_account_preferences(user_id: str) -> Optional[UserPreferences]:
    """Preferences for server-rendered account pages; ``None`` when storage is down."""
    try:
        return _coerce_user_preferences(await _load_user_preferences(user_id))
    except HTTPException:
        return None


def _municipality_code(reference: Any) -> Optional[str]:
    """Belfiore code that prefixes every national cadastral reference."""
    value = str(reference or "").strip().upper()
    if len(value) >= 4 and value[0].isalpha() and value[1:4].isdigit():
        return value[:4]
    return None


async def account_workspace_snapshot(user_id: str) -> Dict[str, Any]:
    """Summarise a user's parcel shortlist for the profile page."""
    try:
        rows = await _saved_parcel_rows(user_id)
    except HTTPException:
        return {"available": False}
    items = [_saved_parcel_row_to_response(row) for row in rows]
    vocabulary = _saved_parcel_status_vocabulary()
    recent = sorted(
        items,
        key=lambda item: item.get("updated_at") or item.get("created_at") or "",
        reverse=True,
    )
    municipalities = {
        code for code in (_municipality_code(item.get("national_reference")) for item in items) if code
    }
    return {
        "available": True,
        "summary": _saved_parcel_summary(items),
        "status_vocabulary": vocabulary,
        "status_labels": {str(entry["value"]): entry.get("label", entry["value"]) for entry in vocabulary},
        "municipality_count": len(municipalities),
        "last_activity": recent[0].get("updated_at") if recent else None,
        "recent": recent[:5],
    }


@api_router.get(
    "/user/preferences",
    responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def get_user_preferences(user: ClerkUser = Depends(get_current_user)):
    """Return the authenticated user's map and interface preferences."""
    stored = await _load_user_preferences(user.id)
    return {"success": True, "preferences": _coerce_user_preferences(stored).model_dump()}


@api_router.put(
    "/user/preferences",
    responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def update_user_preferences(preferences: UserPreferences, user: ClerkUser = Depends(get_current_user)):
    """Replace the authenticated user's preferences, keeping unrelated stored keys."""
    _reject_unknown_preference_layers(preferences)
    stored = await _load_user_preferences(user.id)
    await _store_user_preferences(user.id, {**stored, **preferences.model_dump()})
    return {"success": True, "preferences": preferences.model_dump()}


@api_router.get(
    "/user/export",
    responses={401: {"model": ErrorResponse}, 503: {"model": ErrorResponse}},
)
async def export_user_data(user: ClerkUser = Depends(get_current_user)):
    """Download the authenticated user's saved parcels and preferences as JSON."""
    rows = await _saved_parcel_rows(user.id)
    stored = await _load_user_preferences(user.id)
    now = datetime.now(timezone.utc)
    payload = {
        "exported_at": now.isoformat().replace("+00:00", "Z"),
        "user": {"id": user.id, "email": getattr(user, "email", None) or None},
        "preferences": _coerce_user_preferences(stored).model_dump(),
        "saved_parcels": [_saved_parcel_row_to_response(row) for row in rows],
    }
    return JSONResponse(
        content=jsonable_encoder(payload),
        headers={"Content-Disposition": f'attachment; filename="land-registry-export-{now:%Y%m%d}.json"'},
    )


# User Profile and Dashboard Endpoints

@api_router.get("/user/profile")
async def get_user_profile(user: Optional[ClerkUser] = Depends(get_current_user_optional)):
    """Get user profile information and drawing statistics"""
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    user_id = user.id

    try:
        user_dir = get_user_directory(user_id)

        # Count user's drawing files
        drawing_count = 0
        total_features = 0
        latest_drawing = None

        if user_dir.exists():
            drawing_files = list(user_dir.glob("drawings_*.geojson"))
            drawing_count = len(drawing_files)

            # Get latest drawing info
            if user_dir.joinpath("latest.geojson").exists():
                with open(user_dir.joinpath("latest.geojson"), 'r') as f:
                    latest_data = json.load(f)
                    total_features = len(latest_data.get('features', []))
                    if 'metadata' in latest_data:
                        latest_drawing = latest_data['metadata'].get('timestamp')

        return {
            "success": True,
            "profile": {
                "user_id": user_id,
                "drawing_sessions": drawing_count,
                "total_features": total_features,
                "latest_drawing": latest_drawing,
                "storage_location": str(user_dir)
            }
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get user profile: {str(e)}")

@api_router.get("/user/drawings")
async def list_user_drawings(user: Optional[ClerkUser] = Depends(get_current_user_optional)):
    """List all drawing sessions for authenticated user"""
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    user_id = user.id

    try:
        user_dir = get_user_directory(user_id)

        if not user_dir.exists():
            return {"success": True, "drawings": []}

        drawings = []
        for filepath in user_dir.glob("drawings_*.geojson"):
            try:
                with open(filepath, 'r') as f:
                    data = json.load(f)
                    drawings.append({
                        "filename": filepath.name,
                        "created": filepath.stat().st_mtime,
                        "feature_count": len(data.get('features', [])),
                        "metadata": data.get('metadata', {})
                    })
            except Exception as e:
                logger.error(f"Error reading {filepath}: {e}")
                continue

        # Sort by creation time, newest first
        drawings.sort(key=lambda x: x['created'], reverse=True)

        return {"success": True, "drawings": drawings}

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list user drawings: {str(e)}")


# ============================================================================
# Cadastral Database Query Endpoints
# ============================================================================

# Cadastral database accessors — delegate to CadastralRegistry in dependencies.py

def get_cadastral_db_map() -> CadastralDatabase:
    """Get or create the MAP database instance (fogli)."""
    return _cadastral_registry.get_db_map()


def get_cadastral_db_ple(region: Optional[str] = None) -> Optional[CadastralDatabase]:
    """
    Get or create a PLE database instance for a specific region.

    Args:
        region: Region name (e.g., 'LOMBARDIA', 'lombardia').
                If None, returns the first available PLE database.

    Returns:
        CadastralDatabase instance or None if no PLE databases exist
    """
    return _cadastral_registry.get_db_ple(region)


def get_all_ple_databases() -> dict[str, CadastralDatabase]:
    """
    Get all available PLE databases, loading them if needed.

    Returns:
        Dict mapping region slug to CadastralDatabase instance
    """
    return _cadastral_registry.get_all_ple()


def get_cadastral_db(layer_type: Optional[str] = None, region: Optional[str] = None) -> Optional[CadastralDatabase]:
    """
    Get the appropriate database based on layer type and region.

    Args:
        layer_type: 'map' for fogli, 'ple' for particelle, None for PLE (default)
        region: Region name for PLE queries (e.g., 'LOMBARDIA')

    Returns:
        The appropriate CadastralDatabase instance, or None if not found
    """
    return _cadastral_registry.get_db(layer_type, region)


def _attach_parcel_identity(feature: Dict[str, Any], source: str = "cadastral") -> Dict[str, Any]:
    """Add stable identity fields to a GeoJSON feature when its reference allows it."""
    props = feature.setdefault("properties", {}) or {}
    feature["properties"] = props
    source = str(props.get("source") or source)
    national_reference = props.get("national_reference")
    identity_value = props.get("parcel_identity_id")
    identity_id: Optional[UUID] = None

    if identity_value:
        try:
            identity_id = UUID(str(identity_value))
        except (ValueError, TypeError):
            logger.debug("Ignoring invalid parcel_identity_id in feature: %r", identity_value)
    elif national_reference:
        try:
            identity_id = parcel_identity_id(build_source_key(source, str(national_reference)))
            props["parcel_identity_id"] = str(identity_id)
        except ValueError:
            logger.debug("Could not derive parcel identity for feature reference: %r", national_reference)

    dataset_version = props.get("dataset_version")
    version_value = props.get("parcel_version_id")
    if not version_value and identity_id and dataset_version:
        try:
            version_value = str(parcel_version_id(identity_id, str(dataset_version)))
            props["parcel_version_id"] = version_value
        except ValueError:
            logger.debug("Could not derive parcel version for feature")

    return feature


def _feature_to_lookup_item(
    feature: Dict[str, Any],
    relation: Optional[Literal["within", "intersects"]] = None,
) -> CadastralLookupItem:
    props = feature.get("properties", {}) or {}
    feature = _attach_parcel_identity(feature, str(props.get("source") or "cadastral"))
    props = feature.get("properties", {}) or {}
    national_reference = props.get("national_reference")
    dataset_version = props.get("dataset_version")
    identity_id: Optional[UUID] = None
    version_id: Optional[UUID] = None
    try:
        if props.get("parcel_identity_id"):
            identity_id = UUID(str(props["parcel_identity_id"]))
        if props.get("parcel_version_id"):
            version_id = UUID(str(props["parcel_version_id"]))
    except (ValueError, TypeError):
        logger.debug("Ignoring invalid derived parcel identity fields in lookup feature")
    return CadastralLookupItem(
        feature_id=int(feature.get("id") or 0),
        regione=str(props.get("regione", "")),
        provincia=str(props.get("provincia", "")),
        comune_code=str(props.get("comune_code", "")),
        comune_name=props.get("comune_name"),
        foglio=props.get("foglio"),
        particella=props.get("particella"),
        layer_type=str(props.get("layer_type", "")),
        label=props.get("label"),
        national_reference=national_reference,
        relation=relation,
        geometry=feature.get("geometry"),
        parcel_identity_id=identity_id,
        parcel_version_id=version_id,
        dataset_version=dataset_version,
    )


@api_router.post(
    "/cadastral/point-lookup",
    response_model=CadastralLookupResponse,
    response_model_exclude_none=True,
)
async def point_lookup(
    request: PointLookupRequest = Body(
        ...,
        examples={
            "point_lookup_example": {
                "summary": "Point lookup in PLE layer",
                "value": {
                    "lon": 12.4964,
                    "lat": 41.9028,
                    "regione": "LAZIO",
                    "layer_type": "ple",
                    "limit": 100,
                },
            }
        },
    )
):
    """Lookup cadastral entities containing the provided point."""
    try:
        db = get_cadastral_db(request.layer_type, request.regione)
        if db is None:
            if request.layer_type == "ple" and not request.regione:
                raise HTTPException(
                    status_code=400,
                    detail="Region (regione) is required for PLE point lookup.",
                )
            raise HTTPException(status_code=404, detail="No cadastral database available for requested filters")

        cadastral_filter = CadastralFilter(
            regione=request.regione,
            provincia=request.provincia,
            comune=request.comune,
            layer_type=request.layer_type,
            point=(request.lon, request.lat),
            limit=request.limit,
            offset=0,
        )
        result = db.query(cadastral_filter, as_geojson=True)
        features = result.get("features", [])
        items = [_feature_to_lookup_item(feature) for feature in features]
        return {
            "success": True,
            "total": len(items),
            "items": items,
            "metadata": _geojson_lineage(
                "land-registry.cadastral", request.layer_type, "point-in-polygon lookup"
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Point lookup error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Point lookup failed: {str(e)}")


@api_router.post(
    "/cadastral/zone-overlay-lookup",
    response_model=CadastralLookupResponse,
    response_model_exclude_none=True,
)
async def zone_overlay_lookup(
    request: ZoneOverlayLookupRequest = Body(
        ...,
        examples={
            "overlay_lookup_example": {
                "summary": "Intersecting parcels for a zone geometry",
                "value": {
                    "relation": "intersects",
                    "layer_type": "ple",
                    "regione": "LAZIO",
                    "limit": 1000,
                    "zone_geojson": {
                        "type": "Feature",
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [
                                [
                                    [12.49, 41.89],
                                    [12.49, 41.91],
                                    [12.52, 41.91],
                                    [12.52, 41.89],
                                    [12.49, 41.89],
                                ]
                            ],
                        },
                        "properties": {},
                    },
                },
            }
        },
    )
):
    """Lookup cadastral entities related to a provided zone geometry."""
    try:
        from shapely.geometry import shape as shapely_shape

        db = get_cadastral_db(request.layer_type, request.regione)
        if db is None:
            if request.layer_type == "ple" and not request.regione:
                raise HTTPException(
                    status_code=400,
                    detail="Region (regione) is required for PLE overlay lookup.",
                )
            raise HTTPException(status_code=404, detail="No cadastral database available for requested filters")

        zone_geom = shapely_shape(request.zone_geojson.get("geometry", {}))
        if zone_geom.is_empty or not zone_geom.is_valid:
            raise HTTPException(status_code=400, detail="Invalid zone geometry")

        cadastral_filter = CadastralFilter(
            regione=request.regione,
            provincia=request.provincia,
            comune=request.comune,
            layer_type=request.layer_type,
            intersects_wkt=zone_geom.wkt if request.relation == "intersects" else None,
            within_wkt=zone_geom.wkt if request.relation == "within" else None,
            limit=request.limit,
            offset=0,
        )
        result = db.query(cadastral_filter, as_geojson=True)
        features = result.get("features", [])
        items = [_feature_to_lookup_item(feature, relation=request.relation) for feature in features]

        return {
            "success": True,
            "total": len(items),
            "items": items,
            "metadata": _geojson_lineage(
                "land-registry.cadastral", request.layer_type, "zone geometry overlay lookup"
            ),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Zone overlay lookup error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Zone overlay lookup failed: {str(e)}")


@api_router.post(
    "/cadastral/query",
    response_model=GeoJSONFeatureCollection,
    response_model_exclude_none=True,
)
async def query_cadastral_parcels(request: CadastralQueryRequest):
    """
    Query cadastral parcels with exhaustive filtering.

    Returns GeoJSON FeatureCollection with matching parcels.

    Filter options:
    - Geographic: regione, provincia, comune, comune_name
    - Cadastral: foglio, particella (single, list, or range)
    - Spatial: bounding box, point-in-polygon
    - Temporal: date range
    - Layer type: map (fogli) or ple (particelle)

    Example requests:
    - Get all particelle in a comune: {"regione": "LOMBARDIA", "comune": "I056", "layer_type": "ple"}
    - Get specific foglio: {"comune": "I056", "foglio": 1, "layer_type": "map"}
    - Get particelle range: {"regione": "LOMBARDIA", "comune": "I056", "foglio": 1, "particella_min": 1, "particella_max": 100}
    - Get parcels in bounding box: {"bbox_min_lon": 14.3, "bbox_min_lat": 41.0, "bbox_max_lon": 14.4, "bbox_max_lat": 41.1}

    Note: For PLE queries, the 'regione' parameter is required to select the correct per-region database.
    """
    try:
        # Select database based on layer_type and region
        db = get_cadastral_db(request.layer_type, request.regione)

        if db is None:
            if request.layer_type == 'ple' and not request.regione:
                raise HTTPException(
                    status_code=400,
                    detail="Region (regione) is required for PLE queries. Available regions can be found via /cadastral/databases endpoint."
                )
            raise HTTPException(
                status_code=404,
                detail=f"Database not found for layer_type='{request.layer_type}', region='{request.regione}'"
            )

        cadastral_filter = request.to_cadastral_filter()
        result = db.query(cadastral_filter, as_geojson=True)
        if isinstance(result, dict) and result.get("type") == "FeatureCollection":
            result["features"] = [_attach_parcel_identity(feature) for feature in result.get("features", [])]
            result["metadata"] = _geojson_lineage(
                "land-registry.cadastral", request.layer_type, "cadastral database query"
            )
        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Cadastral query error: {e}")
        raise HTTPException(status_code=500, detail=f"Query failed: {str(e)}")


@api_router.get("/cadastral/hierarchy")
async def get_cadastral_hierarchy(
    regione: Optional[str] = None,
    provincia: Optional[str] = None,
    comune: Optional[str] = None,
    layer_type: Optional[str] = None
):
    """
    Get available values at each hierarchy level for cascading dropdowns.

    Call without parameters to get regions.
    Call with regione to get provinces.
    Call with regione + provincia to get comuni.
    Call with comune to get fogli.

    If layer_type is not specified, returns combined results from both databases.
    For PLE queries with a specific region, uses the per-region PLE database.
    """
    try:
        if layer_type:
            # Use specific database
            db = get_cadastral_db(layer_type, regione)
            if db is None:
                return {}
            return db.get_hierarchy(regione, provincia, comune)
        else:
            # Combine results from MAP database and all PLE databases
            combined = {}

            # Get MAP hierarchy
            try:
                db_map = get_cadastral_db_map()
                map_hierarchy = db_map.get_hierarchy(regione, provincia, comune)
                for key, values in map_hierarchy.items():
                    if key not in combined:
                        combined[key] = set()
                    combined[key].update(values)
            except Exception as e:
                logger.debug(f"Could not get MAP hierarchy: {e}")

            # Get PLE hierarchy from all per-region databases
            ple_dbs = get_all_ple_databases()
            for region_slug, db_ple in ple_dbs.items():
                try:
                    # If regione is specified, only query the matching database
                    if regione:
                        region_slug_normalized = regione.lower().replace(' ', '_').replace('-', '_')
                        if region_slug != region_slug_normalized:
                            continue

                    ple_hierarchy = db_ple.get_hierarchy(regione, provincia, comune)
                    for key, values in ple_hierarchy.items():
                        if key not in combined:
                            combined[key] = set()
                        combined[key].update(values)
                except Exception as e:
                    logger.debug(f"Could not get PLE hierarchy for {region_slug}: {e}")

            # Convert sets to sorted lists
            return {key: sorted(list(values)) for key, values in combined.items()}

    except Exception as e:
        logger.error(f"Hierarchy query error: {e}")
        raise HTTPException(status_code=500, detail=f"Query failed: {str(e)}")


@api_router.get("/cadastral/statistics")
async def get_cadastral_statistics():
    """
    Get database statistics: total parcels, counts by region, layer type.

    Returns combined statistics from MAP and all per-region PLE databases.
    """
    try:
        map_stats = {"total_parcels": 0, "by_region": {}, "spatialite_available": False}

        # Get MAP database stats
        try:
            db_map = get_cadastral_db_map()
            map_stats = db_map.get_statistics()
        except Exception as e:
            logger.warning(f"Could not get MAP database stats: {e}")

        # Get stats from all PLE databases (per-region)
        ple_total = 0
        ple_by_region = {}
        ple_databases_info = {}
        spatialite_available = map_stats.get("spatialite_available", False)

        ple_dbs = get_all_ple_databases()
        for region_slug, db_ple in ple_dbs.items():
            try:
                stats = db_ple.get_statistics()
                region_total = stats.get("total_parcels", 0)
                ple_total += region_total
                spatialite_available = spatialite_available or stats.get("spatialite_available", False)

                # Store per-region stats
                for region, count in stats.get("by_region", {}).items():
                    ple_by_region[region] = ple_by_region.get(region, 0) + count

                ple_databases_info[region_slug] = {
                    "total_parcels": region_total,
                    "by_region": stats.get("by_region", {}),
                }
            except Exception as e:
                logger.warning(f"Could not get PLE stats for {region_slug}: {e}")
                ple_databases_info[region_slug] = {"error": str(e)}

        # Combine statistics
        combined_by_region = {}
        for region, count in map_stats.get("by_region", {}).items():
            combined_by_region[region] = combined_by_region.get(region, 0) + count
        for region, count in ple_by_region.items():
            combined_by_region[region] = combined_by_region.get(region, 0) + count

        return {
            "total_parcels": map_stats.get("total_parcels", 0) + ple_total,
            "map_parcels": map_stats.get("total_parcels", 0),
            "ple_parcels": ple_total,
            "by_region": combined_by_region,
            "by_layer_type": {
                "map": map_stats.get("total_parcels", 0),
                "ple": ple_total,
            },
            "spatialite_available": spatialite_available,
            "databases": {
                "map": {
                    "total_parcels": map_stats.get("total_parcels", 0),
                    "by_region": map_stats.get("by_region", {}),
                },
                "ple": ple_databases_info,
            },
            "ple_databases_count": len(ple_dbs),
        }

    except Exception as e:
        logger.error(f"Statistics query error: {e}")
        raise HTTPException(status_code=500, detail=f"Query failed: {str(e)}")


@api_router.get("/cadastral/databases")
async def list_cadastral_databases():
    """
    List all available cadastral databases.

    Returns information about the MAP database and all per-region PLE databases.
    Useful for frontend to know which regions have PLE data available.
    """
    try:
        databases = {
            "map": None,
            "ple": {},
            "ple_regions": []
        }

        # Check MAP database
        map_path = Path("data/cadastral_map.sqlite")
        if map_path.exists():
            databases["map"] = {
                "path": str(map_path),
                "size_mb": round(map_path.stat().st_size / (1024 * 1024), 2),
                "exists": True
            }
        else:
            databases["map"] = {"exists": False}

        # Discover PLE databases
        ple_dbs = _discover_ple_databases()
        for region_slug, db_path in sorted(ple_dbs.items()):
            databases["ple"][region_slug] = {
                "path": str(db_path),
                "size_mb": round(db_path.stat().st_size / (1024 * 1024), 2),
                "exists": True,
                "region_slug": region_slug,
                # Convert slug back to display name (e.g., emilia_romagna -> EMILIA ROMAGNA)
                "region_display": region_slug.upper().replace('_', ' ')
            }
            databases["ple_regions"].append(region_slug)

        return databases

    except Exception as e:
        logger.error(f"Database listing error: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to list databases: {str(e)}")


@api_router.get(
    "/cadastral/search/{reference}",
    response_model=GeoJSONFeatureCollection,
    response_model_exclude_none=True,
)
async def search_by_reference(reference: str, regione: Optional[str] = None):
    """
    Search for a parcel by its national cadastral reference.

    Examples:
    - Foglio: I056_000100
    - Particella: I056_000100.42

    For particella references, you can optionally specify the region to search in.
    If not specified, searches all available PLE databases.
    """
    try:
        # Determine if it's a foglio or particella reference
        if "." in reference:
            # Particella reference: I056_000100.42
            layer_type = "ple"
        else:
            # Foglio reference: I056_000100
            layer_type = "map"

        features = []

        if layer_type == "map":
            # Search MAP database
            db = get_cadastral_db_map()
            if db:
                with db._get_connection() as conn:
                    rows = conn.execute("""
                        SELECT * FROM cadastral_parcels
                        WHERE national_reference = ?
                    """, (reference,)).fetchall()
                    features.extend(_rows_to_features(rows))
        else:
            # Search PLE databases
            if regione:
                # Search specific region
                db = get_cadastral_db_ple(regione)
                if db:
                    with db._get_connection() as conn:
                        rows = conn.execute("""
                            SELECT * FROM cadastral_parcels
                            WHERE national_reference = ?
                        """, (reference,)).fetchall()
                        features.extend(_rows_to_features(rows))
            else:
                # Search all PLE databases
                ple_dbs = get_all_ple_databases()
                for region_slug, db in ple_dbs.items():
                    try:
                        with db._get_connection() as conn:
                            rows = conn.execute("""
                                SELECT * FROM cadastral_parcels
                                WHERE national_reference = ?
                            """, (reference,)).fetchall()
                            features.extend(_rows_to_features(rows))
                            if features:  # Stop after finding a match
                                break
                    except Exception as e:
                        logger.debug(f"Search error in {region_slug}: {e}")

        if not features:
            raise HTTPException(status_code=404, detail=f"Reference not found: {reference}")

        return {
            "type": "FeatureCollection",
            "features": features,
            "metadata": _geojson_lineage(
                "land-registry.cadastral", layer_type, "national reference lookup"
            ),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Reference search error: {e}")
        raise HTTPException(status_code=500, detail=f"Search failed: {str(e)}")


def _rows_to_features(rows) -> list:
    """Convert database rows to GeoJSON features."""
    features = []
    for row in rows:
        feature = {
            "type": "Feature",
            "id": row['id'],
            "properties": dict(row),
            "geometry": None
        }

        if row['geometry_wkt']:
            try:
                from shapely import wkt
                from shapely.geometry import mapping
                geom = wkt.loads(row['geometry_wkt'])
                feature['geometry'] = mapping(geom)
            except Exception:
                pass

        # Remove WKT from properties
        if 'geometry_wkt' in feature['properties']:
            del feature['properties']['geometry_wkt']
        features.append(_attach_parcel_identity(feature))

    return features

# ============================================================================
# Datashader Tile Generation Endpoints
# ============================================================================

from fastapi.responses import Response, StreamingResponse

# Datashader service accessor — delegates to DatashaderRegistry in dependencies.py

def get_datashader_service():
    """Lazy initialization of datashader service."""
    return _datashader_registry.get_service()


# ============================================================================
# Canonical PostGIS map layers
# ============================================================================

def _address_search_enabled() -> bool:
    return os.getenv("MAP_ADDRESS_SEARCH_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}


def _address_label(match: dict[str, Any], municipality: str) -> str:
    street = str(match.get("street") or "").title()
    number = match.get("civic")
    if number:
        number = f"{number}/{match['exponent']}" if match.get("exponent") else number
        street = f"{street} {number}"
    label = f"{street}, {municipality}" if municipality else street
    if not number and match.get("requested_civic"):
        label += f" (number {match['requested_civic']} not found)"
    return label


_address_municipality_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_ADDRESS_MUNICIPALITY_TTL_SECONDS = 3600
_municipality_index: Optional[tuple[float, list[dict[str, Any]]]] = None
_municipality_index_task: Optional["asyncio.Task[Any]"] = None
_MUNICIPALITY_INDEX_TTL_SECONDS = 6 * 3600


async def _load_municipality_index(search_source: Any) -> list[dict[str, Any]]:
    """Every municipality's name and ISTAT code, read once over the reserved search pool.

    Matching a place name against ``istat.v_comuni_map`` costs about three
    seconds per query (it scans the whole view), which is longer than the page
    waits. Keeping the ~8,000 names in memory makes address lookups instant.
    """
    global _municipality_index
    cached = _municipality_index
    if cached and time.monotonic() - cached[0] < _MUNICIPALITY_INDEX_TTL_SECONDS:
        return cached[1]
    async with search_source.connection_source.connection() as connection:
        rows = await asyncio.wait_for(
            connection.fetch("SELECT t.name AS canonical_name, t.pro_com::text AS istat_code FROM istat.v_comuni_map AS t"),
            timeout=25.0,
        )
    index = [{"canonical_name": r["canonical_name"], "istat_code": r["istat_code"]} for r in rows]
    if index:
        _municipality_index = (time.monotonic(), index)
    return index


def _warm_municipality_index(search_source: Any) -> None:
    """Start loading the name index in the background (once); never blocks or raises."""
    global _municipality_index_task
    if getattr(search_source, "connection_source", None) is None:
        return
    cached = _municipality_index
    if cached and time.monotonic() - cached[0] < _MUNICIPALITY_INDEX_TTL_SECONDS:
        return
    task = _municipality_index_task
    if task is not None and not task.done():
        return
    try:
        task = asyncio.get_running_loop().create_task(_load_municipality_index(search_source))
    except RuntimeError:
        return
    task.add_done_callback(lambda t: t.cancelled() or t.exception())  # retrieve, never log noise
    _municipality_index_task = task


async def _resolve_address_municipalities(search_source: Any, hint: str) -> list[dict[str, Any]]:
    """Municipality candidates for an address's place name.

    Uses the in-memory name index (waiting for its one-time load if needed);
    when the index cannot be built, falls back to the per-query search with a
    longer limit and one retry, remembering the answer for an hour.
    """
    from land_registry.address_search import fold

    wanted = fold(hint)
    if getattr(search_source, "connection_source", None) is not None:
        try:
            running = _municipality_index_task
            if running is not None and not running.done():
                index = await asyncio.wait_for(asyncio.shield(running), timeout=25.0)  # share the in-flight load
            else:
                index = await _load_municipality_index(search_source)
        except Exception as exc:
            logger.warning("Municipality name index unavailable: %s", type(exc).__name__)
            index = []
        if index:
            exact = [m for m in index if fold(m["canonical_name"]) == wanted]
            if exact:
                return exact
            return [m for m in index if fold(m["canonical_name"]).startswith(wanted)][:5]
    key = hint.casefold()
    cached = _address_municipality_cache.get(key)
    if cached and time.monotonic() - cached[0] < _ADDRESS_MUNICIPALITY_TTL_SECONDS:
        return cached[1]
    last_error: Optional[Exception] = None
    for attempt_timeout in (6.0, 8.0):
        try:
            candidates = await asyncio.wait_for(search_source.search_municipalities(hint, 10), timeout=attempt_timeout)
        except Exception as exc:
            last_error = exc
            continue
        if len(_address_municipality_cache) > 512:
            _address_municipality_cache.pop(min(_address_municipality_cache, key=lambda k: _address_municipality_cache[k][0]), None)
        _address_municipality_cache[key] = (time.monotonic(), candidates)
        return candidates
    raise last_error or RuntimeError("municipality lookup failed")


async def _search_addresses(query: str, search_source: Any, limit: int) -> list[dict[str, Any]]:
    """Civic-address results (ANNCSU) for a query such as ``via goethe 1, Palermo``.

    Needs a municipality in the text.  Failures degrade to "no address
    result": the caller still returns municipality/parcel matches.
    """
    from land_registry.address_search import fold, parse_address
    from land_registry.anncsu_lookup import find_addresses

    results: list[dict[str, Any]] = []
    attempted = False
    for parsed in parse_address(query):
        hint = parsed.municipality_hint
        if not hint:
            continue
        attempted = True
        try:
            candidates = await _resolve_address_municipalities(search_source, hint)
        except Exception as exc:
            # Not "no match": the municipality could not be looked up (e.g. the
            # shared pool is busy with tiles). Say so, so the page offers a retry.
            logger.warning("Address municipality resolution failed: %s", type(exc).__name__)
            raise HTTPException(
                status_code=503,
                detail="Address search temporarily unavailable",
                headers={"Retry-After": "2", "Cache-Control": "no-store"},
            ) from exc
        wanted = fold(hint)
        exact = [m for m in candidates if fold(m.get("canonical_name") or "") == wanted]
        pool = exact or [m for m in candidates if fold(m.get("canonical_name") or "").startswith(wanted)][:1]
        for municipality in pool[:3]:
            try:
                matches = await asyncio.wait_for(
                    asyncio.to_thread(find_addresses, str(municipality.get("istat_code") or ""), parsed, 3),
                    timeout=6.0,
                )
            except Exception as exc:
                logger.warning("ANNCSU address lookup failed: %s", type(exc).__name__)
                continue
            name = municipality.get("canonical_name") or ""
            for match in matches:
                data = match.as_dict()
                data["requested_civic"] = parsed.civic_label
                results.append({
                    "kind": "address",
                    "label": _address_label(data, name),
                    "municipality_name": name,
                    "istat_code": data["istat_code"],
                    "lat": data["latitude"], "lon": data["longitude"],
                    "match_level": data["match_level"],
                    "coordinate_method": data["coordinate_method"],
                    "street": data["street"], "civic": data["civic"], "exponent": data["exponent"],
                    "requested_civic": parsed.civic_label,
                    "nearby": data["nearby"],
                    "attribution": data["attribution"],
                })
        if results:
            break
    order = {"address": 0, "address_exponent_dropped": 1, "street": 2, "fuzzy_street": 3}
    results.sort(key=lambda r: order.get(r["match_level"], 9))
    if attempted:
        # Outcome counters only: the query text is never recorded.
        map_metrics.record_event(f"address_search.{results[0]['match_level'] if results else 'no_match'}")
    return results[:limit]


async def _cadastral_hierarchy(call: Any) -> Any:
    """Run one hierarchy read on the cadastral database with the finder's error contract."""
    source = get_map_search_source()
    if source.cadastral_connection_source is None:
        raise HTTPException(
            status_code=503, detail="Cadastral map source unavailable",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )
    try:
        result = await asyncio.wait_for(call(source), timeout=8.0)
    except Exception as exc:
        logger.warning("Cadastral hierarchy lookup failed: %s", exc)
        raise HTTPException(
            status_code=503, detail="Cadastral hierarchy temporarily unavailable",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        ) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="Region not loaded")
    return result


_HIERARCHY_REGION = Query(..., min_length=2, max_length=40, pattern=r"^[A-Za-z][A-Za-z_]*$")
_HIERARCHY_MUNICIPALITY = Query(..., min_length=4, max_length=5, pattern=r"^[A-Za-z]\d{3}[A-Za-z]?$")


@api_router.get("/map/cadastral/regions")
async def map_cadastral_regions():
    """Regions loaded in the cadastral database, for the /map hierarchy finder."""
    return {"regions": await _cadastral_hierarchy(lambda source: source.cadastral_regions())}


@api_router.get("/map/cadastral/provinces")
async def map_cadastral_provinces(region: str = _HIERARCHY_REGION):
    return {"provinces": await _cadastral_hierarchy(lambda source: source.cadastral_provinces(region))}


@api_router.get("/map/cadastral/municipalities")
async def map_cadastral_municipalities(
    region: str = _HIERARCHY_REGION,
    province: str = Query(..., min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$"),
):
    return {
        "municipalities": await _cadastral_hierarchy(
            lambda source: source.cadastral_municipalities(region, province)
        )
    }


@api_router.get("/map/cadastral/sheets")
async def map_cadastral_sheets(region: str = _HIERARCHY_REGION, municipality: str = _HIERARCHY_MUNICIPALITY):
    return {"sheets": await _cadastral_hierarchy(lambda source: source.cadastral_sheets(region, municipality))}


@api_router.get("/map/cadastral/parcels")
async def map_cadastral_parcels(
    region: str = _HIERARCHY_REGION,
    municipality: str = _HIERARCHY_MUNICIPALITY,
    sheet: str = Query(..., min_length=1, max_length=12, pattern=r"^[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*$"),
    parcel: str = Query(..., min_length=1, max_length=24, pattern=r"^[A-Za-z0-9]+(?:[_/.-][A-Za-z0-9]+)*$"),
    limit: int = Query(20, ge=1, le=50),
):
    """Parcels matching a municipality, sheet and parcel number, shaped like /map/search results."""
    matches = await _cadastral_hierarchy(
        lambda source: source.find_cadastral_parcels(region, municipality, sheet, parcel, limit)
    )
    return {
        "results": [
            {
                "kind": "parcel", "id": item["id"], "label": item["reference"], "reference": item["reference"],
                "municipality_name": item.get("municipality_name"), "sheet": item.get("sheet"),
            }
            for item in matches
        ]
    }


@api_router.get("/map/search")
async def search_map(
    response: Response,
    query: str | None = Query(None, min_length=2, max_length=120, description="Search term; use this or q."),
    q: str | None = Query(None, min_length=2, max_length=120, description="Short alias for query."),
    limit: int = Query(20, ge=1, le=50),
):
    """Search stable parcel references and canonical municipality profiles.

    Place-name search is deliberately backed by the allow-listed profile
    relation.  Exact parcel references use the shared cadastral adapter, so
    the direct map works without loading a user file first.
    """
    if query and q and query.strip() != q.strip():
        raise HTTPException(status_code=422, detail="Use either 'query' or 'q', or provide the same value in both.")
    normalized = (query or q or "").strip()
    if len(normalized) < 2:
        raise HTTPException(status_code=422, detail="A search term of at least 2 characters is required.")
    lookup_reference = normalized.upper()
    if _address_search_enabled() and get_map_layer_source().available:
        _warm_municipality_index(get_map_search_source())
    parcel_results: list[dict[str, Any]] = []
    canonical_reference = re.fullmatch(r"[A-Z]\d{3}[A-Z]?\d{4}\d{2}\.\w+", lookup_reference)
    looks_like_parcel_reference = bool(canonical_reference) or ("_" in lookup_reference and "." in lookup_reference)
    source = get_map_layer_source()
    if looks_like_parcel_reference and source.available:
        try:
            # Await the shared startup warm-up so a cold dedicated cadastral
            # pool does not consume the lookup's bounded query deadline.
            await ensure_map_search_source_warm()
            search_source = get_map_search_source()
            matches = await asyncio.wait_for(
                search_source.search_parcels_by_reference(lookup_reference, limit),
                timeout=8.0,
            )
        except asyncio.TimeoutError as exc:
            logger.warning("Map canonical parcel search timed out")
            stale = _stale_map_search(normalized, limit, response)
            if stale is not None:
                return stale
            raise HTTPException(status_code=503, detail="Parcel search temporarily unavailable") from exc
        except Exception as exc:
            logger.warning("Map canonical parcel search failed: %s", exc)
            stale = _stale_map_search(normalized, limit, response)
            if stale is not None:
                return stale
            raise HTTPException(status_code=503, detail="Parcel search temporarily unavailable") from exc
        for item in matches:
            reference = item.get("canonical_reference") or item.get("national_cadastral_reference")
            if reference:
                parcel_results.append({
                    "kind": "parcel", "id": item["id"], "label": reference,
                    "reference": reference, "municipality_name": item.get("municipality_name"),
                    "sheet": item.get("sheet"),
                })
    if not parcel_results and not source.available and "_" in lookup_reference and "." in lookup_reference:
        try:
            parcel = await asyncio.wait_for(
                asyncio.to_thread(stats_service.get_parcel_by_reference, lookup_reference),
                timeout=3,
            )
        except asyncio.TimeoutError as exc:
            logger.warning("Map parcel search timed out")
            raise HTTPException(status_code=503, detail="Parcel search temporarily unavailable") from exc
        except Exception as exc:
            logger.warning("Map parcel search failed: %s", exc)
            raise HTTPException(status_code=503, detail="Parcel search temporarily unavailable") from exc
        if parcel:
            properties = (parcel.get("properties") or {}) if isinstance(parcel, dict) else {}
            parcel_results.append({
                "kind": "parcel",
                "label": normalized,
                "reference": lookup_reference,
                "municipality_name": properties.get("municipality_name") or properties.get("municipality"),
                "sheet": properties.get("sheet") or properties.get("sheet_number") or properties.get("foglio"),
            })

    # Also accept the compact component form used by cadastral finders:
    # ``H501 000100 42`` (comune code, foglio, particella).  Keep the parser
    # intentionally strict so free-form place names cannot become database
    # filters.
    component_match = parse_cadastral_components(lookup_reference)
    if component_match and not parcel_results:
        comune, foglio, particella = component_match
        try:
            collection = await asyncio.wait_for(
                asyncio.to_thread(
                    stats_service.get_parcels,
                    comune,
                    foglio,
                    particella,
                    limit,
                    0,
                    True,
                ),
                timeout=3,
            )
        except asyncio.TimeoutError as exc:
            logger.warning("Map component parcel search timed out")
            raise HTTPException(status_code=503, detail="Parcel search temporarily unavailable") from exc
        except Exception as exc:
            logger.warning("Map component parcel search failed: %s", exc)
            raise HTTPException(status_code=503, detail="Parcel search temporarily unavailable") from exc
        for feature in (collection or {}).get("features", []) if isinstance(collection, dict) else []:
            properties = feature.get("properties") or {}
            reference = (
                properties.get("national_reference")
                or properties.get("NATIONALCADASTRALREFERENCE")
                or properties.get("national_cadastral_reference")
            )
            if reference:
                parcel_results.append({
                    "kind": "parcel",
                    "label": reference,
                    "reference": reference,
                    "municipality_name": properties.get("municipality_name") or properties.get("municipality"),
                    "sheet": properties.get("sheet") or properties.get("sheet_number") or properties.get("foglio"),
                })

    address_results: list[dict[str, Any]] = []
    if (
        source.available
        and _address_search_enabled()
        and not parcel_results
        and not looks_like_parcel_reference
        and component_match is None
    ):
        address_results = await _search_addresses(normalized, get_map_search_source(), limit)

    municipalities: list[dict[str, Any]] = []
    if (
        source.available
        and not parcel_results
        and not address_results
        and not looks_like_parcel_reference
        and component_match is None
    ):
        try:
            search_source = get_map_search_source()
            municipalities = await asyncio.wait_for(
                search_source.search_municipalities(normalized, limit),
                timeout=3.0,
            )
        except asyncio.TimeoutError as exc:
            logger.warning("Map municipality search timed out")
            stale = _stale_map_search(normalized, limit, response)
            if stale is not None:
                return stale
            raise HTTPException(status_code=503, detail="Municipality search temporarily unavailable") from exc
        except Exception as exc:
            logger.warning("Map municipality search failed: %s", exc)
            stale = _stale_map_search(normalized, limit, response)
            if stale is not None:
                return stale
            raise HTTPException(status_code=503, detail="Municipality search temporarily unavailable") from exc

    if not source.available and not parcel_results:
        stale = _stale_map_search(normalized, limit, response)
        if stale is not None:
            return stale
        # An empty 200 here reads as "no match"; the client must be able to
        # tell an unavailable source from a search that found nothing.
        raise HTTPException(
            status_code=503,
            detail="Map search source unavailable",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        )

    payload = {
        "query": normalized,
        "results": parcel_results + address_results + [
            {
                "kind": "municipality",
                "label": item.get("canonical_name") or item.get("istat_code") or "Municipality",
                "municipality": item,
            }
            for item in municipalities
        ],
        "source": "Source-owned canonical map databases",
    }
    _map_search_cache[(normalized.casefold(), limit)] = (time.monotonic(), payload)
    if len(_map_search_cache) > 512:
        oldest = min(_map_search_cache, key=lambda key: _map_search_cache[key][0])
        _map_search_cache.pop(oldest, None)
    return payload

_GEOCODE_TTL_SECONDS = 3600
_geocode_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_geocode_lock = asyncio.Lock()
_geocode_last_call = 0.0


def _geocode_user_agent() -> str:
    return os.getenv("NOMINATIM_USER_AGENT", "AECS4U-LandRegistry/1.0 (map address search)")


def _rank_geocode_hits(hits: list[dict[str, Any]], municipality: Optional[str]) -> list[dict[str, Any]]:
    """Normalise Nominatim hits: building/house first, wrong-city hits dropped."""
    from land_registry.address_search import fold

    wanted = fold(municipality or "")
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in hits:
        try:
            lat, lon = float(hit["lat"]), float(hit["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        address = hit.get("address") or {}
        city = next((address.get(k) for k in ("city", "town", "village", "municipality", "hamlet") if address.get(k)), "")
        if wanted and city and fold(city) != wanted:
            continue
        if hit.get("addresstype") in {"house", "building"} or address.get("house_number"):
            level, rank = "address", 0
        elif hit.get("category") == "highway" or hit.get("addresstype") in {"road", "street"}:
            level, rank = "street", 1
        else:
            level, rank = "place", 2
        key = f"{lat:.4f},{lon:.4f}"
        if key in seen:
            continue
        seen.add(key)
        results.append({
            "kind": "address" if level != "place" else "place",
            "label": hit.get("display_name") or "", "lat": lat, "lon": lon,
            "match_level": level, "context": "Address" if level != "place" else "Place",
            "source": "openstreetmap", "_rank": rank,
            "attribution": "© OpenStreetMap contributors, ODbL",
        })
    results.sort(key=lambda r: r["_rank"])
    for r in results:
        r.pop("_rank", None)
    return results


@api_router.get("/map/geocode")
async def geocode_map_place(
    response: Response,
    query: str = Query(..., min_length=2, max_length=120),
):
    """Server-side place/address fallback through OpenStreetMap Nominatim.

    Called only after an explicit search submit finds nothing in the
    cadastral or ANNCSU sources.  Runs on the server so the usage-policy
    User-Agent, caching and the one-request-per-second limit are enforced in
    one place.  Structured street/city parameters are used when the text
    parses as an address.
    """
    global _geocode_last_call
    from land_registry.address_search import parse_address

    normalized = query.strip()
    cache_key = normalized.casefold()
    cached = _geocode_cache.get(cache_key)
    if cached and time.monotonic() - cached[0] < _GEOCODE_TTL_SECONDS:
        return {"query": normalized, "results": cached[1]}

    params: dict[str, Any] = {
        "format": "jsonv2", "countrycodes": "it", "limit": 8, "addressdetails": 1,
    }
    municipality = None
    parsed = parse_address(normalized)
    if parsed and parsed[0].municipality_hint:
        best = parsed[0]
        municipality = best.municipality_hint
        street = f"{best.civic_label} {best.raw_street}".strip() if best.civic else best.raw_street
        params.update({"street": street, "city": municipality})
    else:
        params["q"] = normalized

    async with _geocode_lock:
        wait = 1.0 - (time.monotonic() - _geocode_last_call)
        if wait > 0:
            await asyncio.sleep(wait)
        _geocode_last_call = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=6.0, follow_redirects=False) as client:
                upstream = await client.get(
                    "https://nominatim.openstreetmap.org/search",
                    params=params,
                    headers={"User-Agent": _geocode_user_agent(), "Accept": "application/json"},
                )
            upstream.raise_for_status()
            hits = upstream.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("Nominatim geocoding failed: %s", type(exc).__name__)
            raise HTTPException(status_code=503, detail="Place search temporarily unavailable") from exc
    results = _rank_geocode_hits(hits if isinstance(hits, list) else [], municipality)
    _geocode_cache[cache_key] = (time.monotonic(), results)
    if len(_geocode_cache) > 256:
        _geocode_cache.pop(min(_geocode_cache, key=lambda k: _geocode_cache[k][0]), None)
    response.headers["Cache-Control"] = "private, max-age=300"
    return {"query": normalized, "results": results}


@api_router.get("/map/catalog", deprecated=True, summary="Compatibility alias for /map/layers")
@api_router.get("/map/layers")
async def get_map_layers():
    """Return the allow-listed canonical spatial layers and their contracts."""
    source = get_map_layer_source()
    try:
        protection_layers = await asyncio.wait_for(
            source.available_protection_layer_ids(), timeout=3
        )
    except asyncio.TimeoutError:
        logger.warning("Protection map-layer readiness check timed out")
        protection_layers = set()
    return {
        "source": "Source-owned PostgreSQL/PostGIS databases",
        "available": source.available,
        "layers": map_layer_catalog(include_protection_ids=protection_layers),
    }


@api_router.post("/map/parcel-flags/{flag}/refresh", status_code=202)
async def start_map_parcel_flag_refresh(
    flag: Literal["has_visura", "is_auction_sale"],
    current_user: ClerkUser = Depends(get_current_superuser),
):
    """Start a superuser-only refresh of a persisted cadastral parcel flag."""
    return await start_parcel_flag_refresh(flag)


@api_router.get("/map/parcel-flags/refresh/{job_id}")
async def get_map_parcel_flag_refresh(
    job_id: UUID,
    current_user: ClerkUser = Depends(get_current_superuser),
):
    """Read the status of a parcel flag refresh started by a superuser."""
    job = get_parcel_flag_refresh(str(job_id))
    if job is None:
        raise HTTPException(status_code=404, detail="Parcel flag refresh job not found")
    return job


@api_router.get("/map/metrics")
async def get_map_metrics():
    """Return privacy-preserving diagnostics in local/debug deployments."""
    public_metrics = os.getenv("MAP_PUBLIC_METRICS", "").strip().lower() in {"1", "true", "yes", "on"}
    if not public_metrics:
        raise HTTPException(status_code=404, detail="Not Found")
    return map_metrics.snapshot()


@api_router.get("/map/layers/health")
async def get_map_layers_health(
    layer_id: Optional[str] = Query(
        None,
        description="Check one catalogued layer instead of the full map catalog.",
    ),
):
    """Return health checks for all canonical layers or one selected layer."""
    source = get_map_layer_source()
    layer_ids = None
    if layer_id is not None:
        try:
            get_map_layer(layer_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        layer_ids = {layer_id}
    if not source.available:
        return {"available": False, "layers": await source.health(layer_ids=layer_ids)}
    try:
        return {
            "available": True,
            "layers": await asyncio.wait_for(source.health(layer_ids=layer_ids), timeout=5),
        }
    except asyncio.TimeoutError as exc:
        logger.warning("Canonical map layer health check timed out")
        raise HTTPException(
            status_code=503,
            detail="Canonical map source health check timed out",
            headers={"Retry-After": "5", "Cache-Control": "no-store"},
        ) from exc
    except Exception as exc:
        logger.warning("Canonical map layer health check failed: %s", exc)
        raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable") from exc


@api_router.post("/map/sister-batch-selection")
async def select_sister_batch_parcels(request: SisterBatchSelectionRequest):
    """Resolve selected map parcels to geometries and SISTER query fields."""
    parcel_ids = list(dict.fromkeys(request.parcel_ids or []))
    if bool(parcel_ids) == (request.geometry is not None):
        raise HTTPException(status_code=422, detail="Provide parcel_ids or one selection geometry")
    if any(parcel_id <= 0 for parcel_id in parcel_ids):
        raise HTTPException(status_code=422, detail="Parcel IDs must be positive")
    if request.geometry is not None:
        from shapely.geometry import shape as shapely_shape

        selection_shape = shapely_shape(request.geometry)
        if selection_shape.is_empty or not selection_shape.is_valid:
            raise HTTPException(status_code=422, detail="Draw a valid, non-empty polygon")
        west, south, east, north = selection_shape.bounds
        if (east - west) * (north - south) > get_map_layer("cadastral-parcels").geojson_max_area:
            raise HTTPException(status_code=422, detail="Selection is too large; zoom in and draw a smaller area")

    source = get_map_layer_source()
    if not source.available:
        raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable")
    try:
        return await asyncio.wait_for(
            source.read_sister_batch_selection(parcel_ids=parcel_ids or None, geometry=request.geometry),
            timeout=20,
        )
    except asyncio.TimeoutError as exc:
        logger.warning("SISTER batch parcel selection timed out")
        raise HTTPException(status_code=503, detail="Parcel selection timed out; try a smaller area") from exc
    except Exception as exc:
        logger.warning("SISTER batch parcel selection failed: %s", exc)
        raise HTTPException(status_code=503, detail="Parcel selection is temporarily unavailable") from exc


@api_router.get("/map/sister-parcels")
async def get_sister_parcel_features(
    west: float = Query(..., ge=-180, le=180),
    south: float = Query(..., ge=-90, le=90),
    east: float = Query(..., ge=-180, le=180),
    north: float = Query(..., ge=-90, le=90),
    limit: int = Query(3000, ge=1, le=5000),
):
    """Return viewport parcel polygons that have records in the SISTER view."""
    if west >= east or south >= north:
        raise HTTPException(status_code=400, detail="Invalid map bounding box")
    source = get_map_layer_source()
    if not source.available:
        raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable")
    try:
        return await asyncio.wait_for(
            source.read_sister_parcels((west, south, east, north), limit=limit),
            timeout=12,
        )
    except asyncio.TimeoutError as exc:
        logger.warning("SISTER parcel map query timed out")
        raise HTTPException(status_code=503, detail="SISTER parcel map query timed out") from exc
    except Exception as exc:
        logger.warning("SISTER parcel map query failed: %s", exc)
        raise HTTPException(status_code=503, detail="SISTER parcel layer unavailable") from exc


@api_router.get("/map/npl-asteflorio-assets")
async def get_npl_asteflorio_asset_features(
    west: float = Query(..., ge=-180, le=180),
    south: float = Query(..., ge=-90, le=90),
    east: float = Query(..., ge=-180, le=180),
    north: float = Query(..., ge=-90, le=90),
    refresh: bool = Query(False, description="Reload the imported NPL asset views."),
):
    """Return municipality-level NPL Aste Florio assets for the current map view."""
    if west >= east or south >= north:
        raise HTTPException(status_code=400, detail="Invalid map bounding box")
    source = get_map_layer_source()
    if not source.available:
        raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable")
    try:
        result = await asyncio.wait_for(
            source.read_npl_asteflorio_assets(
                (west, south, east, north), force_refresh=refresh
            ),
            timeout=15,
        )
        if not result.get("available"):
            raise HTTPException(status_code=503, detail="NPL Aste Florio asset views unavailable")
        return result
    except asyncio.TimeoutError as exc:
        logger.warning("NPL Aste Florio asset map query timed out")
        raise HTTPException(status_code=503, detail="NPL Aste Florio asset map query timed out") from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("NPL Aste Florio asset map query failed: %s", exc)
        raise HTTPException(status_code=503, detail="NPL Aste Florio asset layer unavailable") from exc


@api_router.get("/map/layers/{layer_id}/features")
async def get_map_layer_features(
    layer_id: str,
    west: float = Query(..., ge=-180, le=180),
    south: float = Query(..., ge=-90, le=90),
    east: float = Query(..., ge=-180, le=180),
    north: float = Query(..., ge=-90, le=90),
    limit: int = Query(2000, ge=1, le=5000),
    offset: int = Query(0, ge=0, le=1_000_000),
    zoom: Optional[int] = Query(None, ge=0, le=22),
    flag: Optional[Literal["is_auction_sale"]] = Query(
        None, description="Only features whose boolean flag column is true (filtered in the database)."
    ),
):
    """Return a bounded, paginated WGS84 GeoJSON viewport for one canonical layer."""
    try:
        layer = get_map_layer(layer_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if west >= east or south >= north:
        raise HTTPException(status_code=400, detail="Invalid map bounding box")
    # Dense layers use MVT for broad views. Reject oversized GeoJSON viewports
    # before opening a database connection, and give the client a useful zoom
    # target when it provides its current level.
    viewport = (west, south, east, north)
    zoom_required = geojson_zoom_required(layer, viewport, zoom)
    if zoom_required is not None:
        return {"type": "FeatureCollection", "features": [], "layer": layer.id, "truncated": False, "zoom_required": zoom_required}
    source = get_map_layer_source()
    if not source.available:
        raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable")
    page_size = min(limit, layer.max_features)
    try:
        payload = await source.read_geojson(
            layer.id, viewport, min(page_size + 1, layer.max_features + 1), offset,
            flag=flag, zoom=zoom,
        )
    except Exception as exc:
        if getattr(exc, "sqlstate", None) != "57014":
            raise
        logger.warning("Canonical map layer GeoJSON timed out for %s: %s", layer.id, exc)
        raise HTTPException(
            status_code=503,
            detail="Map layer query timed out; zoom in or retry",
            headers={"Retry-After": "8", "Cache-Control": "no-store"},
        ) from exc
    features = payload.get("features", [])
    payload["truncated"] = len(features) > page_size
    payload["features"] = features[:page_size]
    payload["offset"] = offset
    payload["layer"] = layer.id
    if layer.id == "cadastral-parcels" and payload["features"]:
        # Attribute-table column: does SISTER hold a visura per immobile for the
        # parcel? Left null (unknown) when SISTER cannot be consulted, so the
        # table never claims "no visura" for a parcel it could not check.
        try:
            async def visura_flags():
                names = {}
                for code in source.visura_candidate_codes(payload["features"]):
                    municipality = await stats_service.aget_municipality_by_cadastral_code(code)
                    if municipality:
                        names[code] = (
                            str(municipality.get("name") or municipality.get("official_name") or ""),
                            (str(municipality.get("province") or ""), str(municipality.get("province_sigla") or "")),
                        )
                return await source.read_visura_flags(payload["features"], names)

            flags = await asyncio.wait_for(visura_flags(), timeout=8)
        except Exception as exc:  # the table must still load without SISTER
            logger.warning("SISTER visura flags unavailable: %s", exc)
            flags = None
        for feature in payload["features"]:
            properties = feature.setdefault("properties", {})
            properties["has_visura"] = None if flags is None else flags.get(feature.get("id", properties.get("id")))
    return payload


@api_router.get("/map/layers/{layer_id}/features/{feature_id}")
async def get_map_layer_feature_details(layer_id: str, feature_id: int = ApiPath(..., ge=1)):
    """Return one map feature plus related source records when available."""
    try:
        get_map_layer(layer_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    source = get_map_layer_source()
    if not source.available:
        raise HTTPException(
            status_code=503,
            detail="Canonical PostGIS map source unavailable",
            headers={"Retry-After": "8", "Cache-Control": "no-store"},
        )
    try:
        payload = await source.read_feature_details(layer_id, feature_id)
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "57014":
            logger.warning("Canonical map feature detail timed out for %s/%s: %s", layer_id, feature_id, exc)
            raise HTTPException(
                status_code=503,
                detail="Map feature detail query timed out; retry later",
                headers={"Retry-After": "8", "Cache-Control": "no-store"},
            ) from exc
        logger.warning("Canonical map feature detail failed for %s/%s: %s", layer_id, feature_id, exc)
        raise HTTPException(
            status_code=503,
            detail="Canonical PostGIS map source unavailable",
            headers={"Retry-After": "8", "Cache-Control": "no-store"},
        ) from exc
    if payload is None:
        raise HTTPException(status_code=404, detail="Map feature not found")
    return payload


@api_router.get("/tiles/map-layers/{layer_id}/{z}/{x}/{y}.pbf")
async def get_map_layer_tile(layer_id: str, z: int, x: int, y: int):
    """Serve an attribute-bearing vector tile for a canonical spatial layer."""
    try:
        layer = get_map_layer(layer_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if z < 0 or z > 22 or x < 0 or y < 0 or x >= (1 << z) or y >= (1 << z):
        raise HTTPException(status_code=400, detail="Invalid tile coordinates")
    if z < layer.min_zoom:
        return Response(content=b"", media_type="application/vnd.mapbox-vector-tile")
    source = get_map_layer_source()
    if not source.available:
        raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable", headers={"Retry-After": "8", "Cache-Control": "no-store"})
    try:
        tile_bytes = await map_tile_cache.get_or_fetch(
            (layer.id, layer.tile_revision, z, x, y), lambda: source.read_mvt(layer.id, z, x, y)
        )
    except Exception as exc:
        logger.warning("Canonical map layer tile failed for %s/%s/%s/%s: %s", layer_id, z, x, y, exc)
        raise HTTPException(status_code=503, detail="Canonical PostGIS map layer unavailable", headers={"Retry-After": "8", "Cache-Control": "no-store"}) from exc
    return Response(
        content=tile_bytes,
        media_type="application/vnd.mapbox-vector-tile",
        headers={"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"},
    )


@api_router.get("/tiles/datashader/{z}/{x}/{y}.png")
async def get_datashader_tile(
    z: int,
    x: int,
    y: int,
    region: Optional[str] = None,
    colormap: str = "fire",
    agg: str = "count",
):
    """
    Generate datashader-based map tiles for high-performance visualization.

    Compatible with Leaflet TileLayer for seamless integration.

    Args:
        z: Zoom level (0-18)
        x: Tile X coordinate
        y: Tile Y coordinate
        region: Optional region filter
        colormap: Color palette (fire, viridis, blues, etc.)
        agg: Aggregation type (count, mean, sum)

    Returns:
        PNG tile image
    """
    try:
        service = get_datashader_service()

        # Run datashader tile generation in thread pool (CPU-intensive)
        tile_bytes = await asyncio.to_thread(
            service.generate_tile,
            x, y, z,
            region=region,
            agg_type=agg,
            colormap=colormap
        )

        return Response(
            content=tile_bytes,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800",
                "Access-Control-Allow-Origin": "*",
            },
        )
    except Exception as e:
        logger.error(f"Datashader tile error {z}/{x}/{y}: {e}", exc_info=True)
        # The service factory itself may have failed because Datashader is an
        # optional dependency. Do not call it again from the fallback path.
        return Response(
            content=empty_datashader_tile(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )


@api_router.get("/tiles/cadastral-boundaries/{z}/{x}/{y}.png")
async def get_cadastral_boundary_tile(
    z: int,
    x: int,
    y: int,
    layer: str = Query(
        "map",
        pattern="^(map|ple)$",
        description="map=foglio (sheet) outlines, ple=particella (parcel) outlines",
    ),
):
    """
    Generate a map tile of actual cadastral boundary polygons. The canonical
    source is the dedicated cadastral PostGIS database; FlatGeobuf files
    remain the raster fallback when that source is unavailable.

    Unlike /tiles/datashader/{z}/{x}/{y}.png (a centroid density heatmap
    sourced from the cadastral DB), this reads real polygon geometry
    filtered to the tile's bounding box and draws its outline only (no
    fill) — intended as a Leaflet TileLayer overlay that sits on top of the
    base map without hiding it.

    Returns:
        PNG tile image (transparent where there is no data for this tile)
    """
    try:
        service = get_datashader_service()

        tile_bytes = await asyncio.to_thread(
            service.generate_boundary_tile, x, y, z, layer
        )

        return Response(
            content=tile_bytes,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800",
                "Access-Control-Allow-Origin": "*",
            },
        )
    except Exception as e:
        logger.error(f"Cadastral boundary tile error {z}/{x}/{y}: {e}", exc_info=True)
        return Response(
            content=empty_datashader_tile(),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=3600"},
        )


@api_router.get("/tiles/cadastral-boundaries/{z}/{x}/{y}.pbf")
async def get_cadastral_boundary_mvt(
    z: int,
    x: int,
    y: int,
    layer: str = Query(
        "map",
        pattern="^(map|ple)$",
        description="map=foglio (sheet) outlines, ple=particella (parcel) outlines",
    ),
):
    """Serve compact PostGIS vector tiles, with the browser using PNG fallback."""
    service = get_datashader_service()
    if not getattr(service, "boundary_mvt_available", lambda: False)():
        raise HTTPException(status_code=503, detail="PostGIS cadastral vector tiles unavailable")
    try:
        tile_bytes = await asyncio.to_thread(service.generate_boundary_mvt, x, y, z, layer)
        return Response(
            content=tile_bytes,
            media_type="application/vnd.mapbox-vector-tile",
            headers={
                "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800",
                "Access-Control-Allow-Origin": "*",
            },
        )
    except Exception as e:
        logger.warning("Cadastral boundary MVT error %s/%s/%s: %s", z, x, y, e)
        raise HTTPException(status_code=503, detail="PostGIS cadastral vector tiles unavailable") from e


@api_router.get("/cadastral-identify")
async def identify_cadastral_feature(
    lat: float,
    lng: float,
    layer: str = Query(
        "ple",
        pattern="^(map|ple)$",
        description="map=foglio (sheet), ple=particella (parcel)",
    ),
):
    """
    Find the foglio/particella polygon under a map click, for a popup —
    the /tiles/cadastral-boundaries tiles are rasterized PNGs with no
    per-feature tooltip of their own, so this does the lookup on demand
    against the source FlatGeobuf files instead.

    Returns:
        {"found": false} or {"found": true, ...display fields}
    """
    try:
        service = get_datashader_service()
        result = await asyncio.to_thread(service.identify_feature, lat, lng, layer)
        if result is None:
            return {"found": False}
        return {"found": True, **_json_safe(result)}
    except Exception as e:
        logger.error(f"Cadastral identify error at ({lat}, {lng}): {e}", exc_info=True)
        return {"found": False}


@api_router.get("/datashader/heatmap/{region}")
async def get_datashader_heatmap(
    region: str,
    width: int = 800,
    height: int = 600,
    colormap: str = "fire",
):
    """
    Generate full-region density heatmap using datashader.

    Useful for overview visualizations and statistical analysis.

    Args:
        region: Region name (e.g., "LOMBARDIA")
        width: Image width in pixels (default 800)
        height: Image height in pixels (default 600)
        colormap: Color palette name (fire, viridis, blues, etc.)

    Returns:
        PNG heatmap image
    """
    try:
        service = get_datashader_service()

        # Run in thread pool (CPU-intensive)
        img_bytes = await asyncio.to_thread(
            service.generate_density_heatmap,
            region, width, height, colormap
        )

        return Response(
            content=img_bytes,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=7200",  # Cache for 2 hours
                "Content-Disposition": f'inline; filename="{region}_heatmap.png"',
            },
        )
    except Exception as e:
        logger.error(f"Datashader heatmap error for {region}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate heatmap: {str(e)}")


@api_router.get("/datashader/categorical/{region}")
async def get_datashader_categorical(
    region: str,
    field: str = "foglio",
    width: int = 800,
    height: int = 600,
):
    """
    Generate categorical map colored by field value (e.g., foglio, property type).

    Args:
        region: Region name
        field: Field name for categorization (foglio, particella, etc.)
        width: Image width in pixels
        height: Image height in pixels

    Returns:
        PNG categorical map image
    """
    try:
        service = get_datashader_service()

        # Run in thread pool
        img_bytes = await asyncio.to_thread(
            service.generate_categorical_map,
            region, field, width, height
        )

        return Response(
            content=img_bytes,
            media_type="image/png",
            headers={
                "Cache-Control": "public, max-age=7200",
                "Content-Disposition": f'inline; filename="{region}_{field}_map.png"',
            },
        )
    except Exception as e:
        logger.error(f"Datashader categorical map error for {region}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to generate map: {str(e)}")


# ============================================================================
# GHSL (Global Human Settlement Layer) Endpoints
# ============================================================================

@api_router.get("/ghsl/status")
async def ghsl_status():
    """Check whether a GHSL raster is available and which file is active."""
    from land_registry.dependencies import _ghsl_registry
    service = _ghsl_registry.get_service()
    if service is None:
        return {"available": False, "raster_path": None, "data_dir": None}
    return service.status_info()


@api_router.get(
    "/ghsl/ucdb",
    response_model=GeoJSONFeatureCollection,
    response_model_exclude_none=True,
)
async def ghsl_ucdb():
    """Return Italian urban centres from UCDB (GeoJSON FeatureCollection)."""
    from land_registry.dependencies import _ghsl_registry
    service = _ghsl_registry.get_service()
    if service is None:
        raise HTTPException(status_code=503, detail="GHSL service not available")
    ucdb = service.get_ucdb_italy()
    if ucdb is None or ucdb.empty:
        return {
            "type": "FeatureCollection",
            "features": [],
            "count": 0,
            "metadata": _geojson_lineage("GHSL", "UCDB", "UCDB Italy filter"),
        }
    geojson = json.loads(ucdb.to_json())
    geojson["count"] = len(ucdb)
    geojson["metadata"] = _geojson_lineage("GHSL", "UCDB", "UCDB Italy filter")
    return geojson


@api_router.post("/ghsl/enrich")
async def ghsl_enrich(mode: str = "broad"):
    """Re-enrich current GDF with GHSL classification (e.g. after mode change)."""
    from land_registry.dependencies import _ghsl_registry
    service = _ghsl_registry.get_service()
    if service is None or not service.available:
        raise HTTPException(status_code=503, detail="GHSL raster not available")

    current_gdf = get_current_gdf()
    if current_gdf is None or current_gdf.empty:
        raise HTTPException(status_code=400, detail="No data loaded")

    # Strip existing GHSL columns so enrichment re-processes all rows
    for col in ("ghsl_class_code", "ghsl_class_label", "urban_status"):
        if col in current_gdf.columns:
            current_gdf.drop(columns=[col], inplace=True)

    service.enrich_geodataframe(current_gdf, mode=mode)
    set_current_gdf(current_gdf)

    stats = {
        "total": len(current_gdf),
        "urban": int((current_gdf.get("urban_status") == "urban").sum()) if "urban_status" in current_gdf.columns else 0,
        "not_urban": int((current_gdf.get("urban_status") == "not_urban").sum()) if "urban_status" in current_gdf.columns else 0,
        "unknown": int((current_gdf.get("urban_status") == "unknown").sum()) if "urban_status" in current_gdf.columns else 0,
        "mode": mode,
    }
    return stats


# ============================================================================
# FlatGeobuf (FGB) API Endpoints
# ============================================================================

def _fgb_directory() -> Path:
    """Resolve the configured FGB root, including the shared data mount."""
    from land_registry.config import spatialite_settings

    configured = os.getenv("SPATIALITE_FGB_DIRECTORY") or os.getenv("FGB_DIRECTORY")
    root = Path(configured or spatialite_settings.fgb_directory).expanduser()
    if (root / "ITALIA").is_dir():
        return root / "ITALIA"
    return root


def _iter_fgb_files(fgb_dir: Path):
    """Yield regional and municipality FGB files without an unrestricted rglob."""
    if not fgb_dir.is_dir():
        return

    # Legacy/regional layout: cadastral_{map,ple}.<region>.fgb.
    yield from fgb_dir.glob("cadastral_*.fgb")

    # Provisioned shared-volume layout: REGION/PROVINCE/COMUNE/file.fgb.
    try:
        for region_dir in fgb_dir.iterdir():
            if not region_dir.is_dir():
                continue
            for province_dir in region_dir.iterdir():
                if not province_dir.is_dir():
                    continue
                for municipality_dir in province_dir.iterdir():
                    if not municipality_dir.is_dir():
                        continue
                    yield from municipality_dir.glob("*_map.fgb")
                    yield from municipality_dir.glob("*_ple.fgb")
    except OSError:
        return

@api_router.get("/fgb/regions")
async def list_fgb_regions():
    """
    List all available FGB regions.
    Returns a list of regions with their available files.
    """
    try:
        fgb_dir = _fgb_directory()

        # Check if directory exists and is accessible
        if not fgb_dir.exists():
            logger.warning(f"FGB directory does not exist: {fgb_dir}")
            return {"regions": []}

        regions = {}

        for fgb_file in _iter_fgb_files(fgb_dir):
            relative = fgb_file.relative_to(fgb_dir)
            parts = fgb_file.stem.split('.')
            if len(parts) >= 2 and parts[0] in ("cadastral_map", "cadastral_ple"):
                # Regional filename: cadastral_{type}.<region>.fgb.
                region_slug = parts[1].lower()
                layer_type = "map" if parts[0].endswith("_map") else "ple"
            elif len(relative.parts) >= 4 and relative.parts[0].upper() != "ITALIA":
                # Municipality filename: REGION/PROVINCE/COMUNE/*_{type}.fgb.
                region_slug = relative.parts[0].strip().lower().replace(' ', '_')
                layer_type = "map" if fgb_file.stem.endswith("_map") else "ple"
            else:
                continue

            entry = regions.setdefault(region_slug, {
                "slug": region_slug,
                "name": region_slug.replace('_', ' ').title(),
                "map_file": None,
                "ple_file": None,
            })
            # Keep the legacy API shape. For nested data this is a sample
            # municipality file; the region itself remains selectable.
            entry[f"{layer_type}_file"] = entry[f"{layer_type}_file"] or fgb_file.name
        
        # Convert to list and sort by name
        region_list = sorted(regions.values(), key=lambda x: x["name"])
        
        return {"regions": region_list}
    
    except Exception as e:
        logger.error(f"Error listing FGB regions: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to list regions: {str(e)}")


@api_router.get("/fgb/metadata/{region_slug}/{layer_type}")
async def get_fgb_metadata(region_slug: str, layer_type: str):
    """
    Get metadata for a specific FGB file.
    """
    try:
        from land_registry.config import spatialite_settings

        if layer_type not in ["map", "ple"]:
            raise HTTPException(status_code=400, detail="layer_type must be 'map' or 'ple'")

        fgb_dir = Path(spatialite_settings.fgb_directory)
        filename = f"cadastral_{layer_type}.{region_slug}.fgb"
        fgb_path = fgb_dir / filename
        
        if not fgb_path.exists():
            raise HTTPException(status_code=404, detail=f"FGB file not found: {filename}")
        
        # Get file size
        size = fgb_path.stat().st_size
        
        # Try to get feature count from FGB header if possible
        # For now, return basic metadata
        return {
            "filename": filename,
            "size": size,
            "layer_type": layer_type,
            "region": region_slug.replace('_', ' ').title(),
            "path": str(fgb_path)
        }
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting FGB metadata: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to get metadata: {str(e)}")


@api_router.get("/fgb/load/{region_slug}/{layer_type}")
async def load_fgb_file(region_slug: str, layer_type: str):
    """
    Load a FGB file and return as GeoJSON.
    This endpoint reads the FGB file and converts it to GeoJSON for map display.
    """
    try:
        from land_registry.config import spatialite_settings

        if layer_type not in ["map", "ple"]:
            raise HTTPException(status_code=400, detail="layer_type must be 'map' or 'ple'")

        fgb_dir = Path(spatialite_settings.fgb_directory)
        filename = f"cadastral_{layer_type}.{region_slug}.fgb"
        fgb_path = fgb_dir / filename
        
        if not fgb_path.exists():
            raise HTTPException(status_code=404, detail=f"FGB file not found: {filename}")
        
        logger.info(f"Loading FGB file: {fgb_path}")
        
        # Read FGB file using geopandas
        gdf = gpd.read_file(fgb_path)

        # Tag layer type and set feature_id for adjacency analysis
        gdf["layer_type"] = layer_type
        gdf["feature_id"] = range(len(gdf))

        # Merge into current_gdf so adjacency analysis works immediately
        existing_gdf = get_current_gdf()
        if existing_gdf is not None and not existing_gdf.empty:
            combined = gpd.pd.concat([existing_gdf, gdf], ignore_index=True)
            combined["feature_id"] = range(len(combined))
            set_current_gdf(combined)
        else:
            set_current_gdf(gdf.copy())

        # Convert to GeoJSON
        geojson = json.loads(gdf.to_json())

        logger.info(f"Loaded {len(gdf)} features from {filename}")

        return {
            "success": True,
            "filename": filename,
            "feature_count": len(gdf),
            "layer_type": layer_type,
            "region": region_slug.replace('_', ' ').title(),
            "geojson": geojson
        }
    
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error loading FGB file: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to load FGB file: {str(e)}")


# ============================================================================
# Progressive / Streaming Cadastral File Loading
# ============================================================================

@api_router.post("/load-cadastral-files-stream/")
async def load_cadastral_files_stream(request: CadastralFileRequest):
    """
    Stream cadastral file loading results as NDJSON (newline-delimited JSON).

    Each line is a JSON object with one of these event types:
    - {"event": "start", "total_files": N}
    - {"event": "progress", "file_index": i, "file_path": "...", "status": "loading"}
    - {"event": "layer", "file_index": i, "layer_name": "...", "geojson": {...}, "feature_count": N, "completed_files": N, "total_files": N}
    - {"event": "error", "file_index": i, "file_path": "...", "error": "...", "completed_files": N, "total_files": N}
    - {"event": "complete", "total_layers": N, "total_features": N, "load_time_seconds": T, "bounds": {...}}

    This allows the frontend to render parcels progressively as each file loads,
    instead of waiting for all files to complete and reloading the page.
    """
    file_paths = request.file_paths
    clear_existing = request.clear_existing

    if not file_paths:
        raise HTTPException(status_code=400, detail="No file paths provided")

    async def stream_files():
        import time

        use_local = cadastral_settings.use_local_files
        local_root = get_cadastral_data_root()

        # Clear existing data if requested
        if clear_existing:
            from land_registry.map import clear_current_layers
            clear_current_layers()
            set_current_gdf(None)

        # Save pre-existing GDF (for append mode) before the load starts.  The
        # stream endpoint used to concatenate this frame with every completed
        # layer.  That made loading N files increasingly expensive because the
        # complete accumulated frame was copied after each file (O(N^2)).
        original_existing_gdf = None if clear_existing else get_current_gdf()

        # Create S3 client only if needed
        s3_client = None
        bucket = None
        if not use_local:
            s3_client = boto3.client("s3", config=Config(signature_version=UNSIGNED))
            bucket = s3_settings.s3_bucket_name

        # Send start event
        yield json.dumps({"event": "start", "total_files": len(file_paths)}) + "\n"

        start_time = time.time()
        all_gdfs = []
        total_features = 0
        feature_offset = len(original_existing_gdf) if original_existing_gdf is not None else 0
        completed_files = 0
        layers_data = {}

        # Start file reads concurrently, but keep the number of GDAL/S3 jobs
        # bounded.  The previous implementation awaited each read in the loop,
        # so total latency was the sum of every file's read/parse/area/JSON work.
        max_concurrent_loads = min(8, len(file_paths))
        load_semaphore = asyncio.Semaphore(max_concurrent_loads)

        async def load_one(index: int, file_path: str):
            async with load_semaphore:
                try:
                    result = await asyncio.to_thread(
                        _load_single_file,
                        file_path, use_local, local_root, s3_client, bucket
                    )
                    result = _clip_cadastral_result(result, request.bbox)
                    return index, file_path, result, None
                except Exception as exc:
                    return index, file_path, None, exc

        load_tasks = [
            asyncio.create_task(load_one(i, file_path))
            for i, file_path in enumerate(file_paths)
        ]

        # Announce the queued work straight away.  This event is part of the
        # documented protocol but was never emitted, so the client had no file
        # name to display and its progress callback never fired at all.
        for i, file_path in enumerate(file_paths):
            yield json.dumps({
                "event": "progress",
                "file_index": i,
                "file_path": os.path.basename(file_path),
                "status": "loading",
                "completed_files": completed_files,
                "total_files": len(file_paths),
            }) + "\n"

        try:
            pending = set(load_tasks)
            while pending:
                # A single large cadastral file can take tens of seconds to
                # read, tag and serialize.  Waiting only on completion left the
                # stream silent for that whole span, which reads as a hang.
                # Time-box the wait so a heartbeat keeps the client informed.
                done, pending = await asyncio.wait(
                    pending, timeout=2.0, return_when=asyncio.FIRST_COMPLETED
                )

                if not done:
                    yield json.dumps({
                        "event": "progress",
                        "status": "loading",
                        "elapsed_seconds": round(time.time() - start_time, 1),
                        "completed_files": completed_files,
                        "total_files": len(file_paths),
                    }) + "\n"
                    continue

                for completed_task in done:
                    i, file_path, result, load_error = completed_task.result()

                    if load_error is not None:
                        completed_files += 1
                        logger.error(f"Error streaming file {file_path}: {load_error}")
                        layers_data[os.path.basename(file_path)] = {"error": str(load_error)}
                        yield json.dumps({
                            "event": "error",
                            "file_index": i,
                            "file_path": os.path.basename(file_path),
                            "error": str(load_error),
                            "completed_files": completed_files,
                            "total_files": len(file_paths),
                        }) + "\n"
                        continue

                    if "error" in result:
                        completed_files += 1
                        layer_name = os.path.basename(result["file_path"])
                        layers_data[layer_name] = {"error": result["error"]}
                        yield json.dumps({
                            "event": "error",
                            "file_index": i,
                            "file_path": os.path.basename(file_path),
                            "error": result["error"],
                            "completed_files": completed_files,
                            "total_files": len(file_paths),
                        }) + "\n"
                        continue

                    gdf = result["gdf"]
                    layer_name = result["layer_name"]
                    feature_count = result["feature_count"]

                    # Infer layer type from filename (_PLE = particelle, _MAP = mappa)
                    name_upper = layer_name.upper()
                    if "_PLE" in name_upper:
                        layer_type = "ple"
                    elif "_FLE" in name_upper:
                        layer_type = "ple"
                    else:
                        layer_type = "map"

                    # Tag each feature with the layer_type so the frontend can colour by type.
                    # Completion order is intentionally used here: feature IDs are
                    # re-numbered once on the final combined frame below.
                    gdf["layer_type"] = layer_type
                    gdf["feature_id"] = range(feature_offset, feature_offset + len(gdf))
                    feature_offset += len(gdf)
                    # GeoJSON conversion is CPU-heavy for cadastral layers.  Keep
                    # it out of the event loop so other file jobs can continue
                    # completing while a large layer is being serialized.
                    layer_geojson = await asyncio.to_thread(
                        lambda: json.loads(gdf.to_json())
                    )

                    layers_data[layer_name] = {
                        "geojson": layer_geojson,
                        "feature_count": feature_count,
                        "source_file": file_path,
                        "layer_name": layer_name,
                    }
                    all_gdfs.append(gdf)
                    total_features += feature_count
                    completed_files += 1

                    # Stream the layer data so the frontend can render immediately.
                    # The global GeoDataFrame is consolidated once after all jobs
                    # finish; repeatedly concatenating it here was the main O(N^2)
                    # latency source.
                    yield json.dumps({
                        "event": "layer",
                        "file_index": i,
                        "layer_name": layer_name,
                        "layer_type": layer_type,
                        "geojson": layer_geojson,
                        "feature_count": feature_count,
                        "completed_files": completed_files,
                        "total_files": len(file_paths),
                    }) + "\n"
        finally:
            # If the browser cancels/closes the stream, do not leave file loads
            # running in the background.
            for task in load_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*load_tasks, return_exceptions=True)

        # Update global state with all loaded data
        existing_layers = get_current_layers() or {}
        combined_layers = existing_layers.copy()
        combined_layers.update(layers_data)
        set_current_layers(combined_layers)

        # Consolidate the application state once.  This preserves append mode
        # and makes adjacency analysis available when the stream completes,
        # without copying all prior layers after every file.
        new_bounds = None
        if all_gdfs:
            new_combined_gdf = gpd.pd.concat(all_gdfs, ignore_index=True)
            final_parts = (
                ([original_existing_gdf] if original_existing_gdf is not None else [])
                + [new_combined_gdf]
            )
            final_gdf = gpd.pd.concat(final_parts, ignore_index=True)
            final_gdf["feature_id"] = range(len(final_gdf))
            set_current_gdf(final_gdf)
            try:
                bounds = new_combined_gdf.total_bounds
                if bounds is not None and len(bounds) == 4:
                    new_bounds = {
                        "south": float(bounds[1]),
                        "west": float(bounds[0]),
                        "north": float(bounds[3]),
                        "east": float(bounds[2]),
                    }
            except Exception as e:
                logger.warning(f"Could not calculate bounds: {e}")
        elif clear_existing:
            # Keep the clear-existing contract even when every selected file
            # failed to load.
            set_current_gdf(None)

        load_time = time.time() - start_time
        successful = len([layer for layer in layers_data.values() if "error" not in layer])

        # Send completion event
        yield json.dumps({
            "event": "complete",
            "total_layers": successful,
            "total_features": total_features,
            "load_time_seconds": round(load_time, 2),
            "bounds": new_bounds,
        }) + "\n"

    return StreamingResponse(
        stream_files(),
        media_type="application/x-ndjson",
        headers={
            "Cache-Control": "no-cache",
            # Defeat buffering at every layer between here and the browser.
            # X-Accel-Buffering covers nginx; Content-Encoding covers Starlette's
            # GZipMiddleware, which otherwise feeds each event into a shared
            # zlib stream.  GzipFile.write() does not flush, so the small
            # start/progress events compress to nothing and the browser
            # receives the whole stream in one burst at the end -- progress
            # events are useless if they all arrive after the work is done.
            # Starlette's responders skip any response that already declares a
            # Content-Encoding, which is the supported way to opt out.
            "Content-Encoding": "identity",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
        },
    )


# ============================================================================
# Adjacency Export Endpoints
# ============================================================================

@api_router.post("/export-adjacency/{fmt}")
async def export_adjacency(fmt: str, rows: List[Dict[str, Any]] = Body(...)):
    """Export adjacency rows to CSV, Excel, or Parquet."""
    if fmt not in ("csv", "xlsx", "parquet"):
        raise HTTPException(status_code=400, detail="fmt must be csv, xlsx, or parquet")

    if not rows:
        raise HTTPException(status_code=400, detail="No rows provided")

    df = pd.DataFrame(rows)

    if fmt == "csv":
        csv_data = df.to_csv(index=False)
        return StreamingResponse(
            iter([csv_data]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=adjacency.csv"},
        )

    if fmt == "xlsx":
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            raise HTTPException(status_code=500, detail="openpyxl not installed")
        buf = BytesIO()
        df.to_excel(buf, index=False)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": "attachment; filename=adjacency.xlsx"},
        )

    if fmt == "parquet":
        try:
            import pyarrow  # noqa: F401
        except ImportError:
            raise HTTPException(status_code=500, detail="pyarrow not installed")
        buf = BytesIO()
        df.to_parquet(buf, index=False)
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/octet-stream",
            headers={"Content-Disposition": "attachment; filename=adjacency.parquet"},
        )
