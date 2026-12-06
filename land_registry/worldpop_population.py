"""Cached, source-labelled WorldPop estimates for selected parcel polygons.

WorldPop returns modelled population counts on a 100 m grid. A parcel query is
an area aggregate from those cells, not a count of identified occupants. The
API does not publish a parcel-specific confidence interval, so this adapter
reports that limitation explicitly rather than inventing a confidence score.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx

log = logging.getLogger(__name__)

WORLDPOP_API_URL = "https://api.worldpop.org/v3/population"
WORLDPOP_API_DOCS_URL = "https://api.worldpop.org/v3/documentation"
WORLDPOP_API_VERSION = "v3"
WORLDPOP_DATASET_VERSION = "WorldPop Global2 R2025A, 100 m"
WORLDPOP_DATA_YEAR = 2025
WORLDPOP_LICENSE = "CC BY 4.0"
WORLDPOP_TIMEOUT_SECONDS = 8.0
WORLDPOP_REQUEST_WALL_TIMEOUT_SECONDS = 12.0
WORLDPOP_CACHE_DAYS = 30
MAX_GEOMETRY_VERTICES = 5000
# WorldPop documents anonymous limits of 60 requests/minute, 1,000/day and
# three concurrent requests per source IP. Leave minute/day headroom for other
# callers sharing the egress IP and coordinate this app's instances via Postgres.
WORLDPOP_PROVIDER_MINUTE_BUDGET = 50
WORLDPOP_PROVIDER_DAILY_BUDGET = 900
WORLDPOP_PROVIDER_CONCURRENCY_LIMIT = 3
WORLDPOP_PROVIDER_SLOT_LEASE_SECONDS = 30

_memory_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_request_locks: dict[str, asyncio.Lock] = {}
_lock_guard = asyncio.Lock()


@asynccontextmanager
async def _worldpop_api_slot():
    """Reserve shared per-IP request budget and one distributed concurrency slot.

    Short database leases coordinate separate Cloud Run instances without
    holding a database connection while the outbound request runs. A dead
    instance's slot becomes available after the total HTTP deadline plus a
    buffer.
    Fail closed if the coordinator is unavailable; an uncoordinated request
    could consume the shared per-IP quota.
    """
    from land_registry.database import get_async_db

    pool = await get_async_db().get_pool()
    owner = uuid4()
    slot = None
    rate_limit_reason = None
    try:
        async with pool.acquire(timeout=2.0) as connection:
            slot_row = await connection.fetchrow(
                """WITH candidate AS (
                       SELECT slot_id
                       FROM worldpop_api_request_slots
                       WHERE lease_until IS NULL OR lease_until <= CURRENT_TIMESTAMP
                       ORDER BY slot_id
                       FOR UPDATE SKIP LOCKED
                       LIMIT 1
                   )
                   UPDATE worldpop_api_request_slots AS available
                   SET lease_owner = $1,
                       lease_until = CURRENT_TIMESTAMP + ($2::int * INTERVAL '1 second')
                   FROM candidate
                   WHERE available.slot_id = candidate.slot_id
                   RETURNING available.slot_id""",
                owner,
                WORLDPOP_PROVIDER_SLOT_LEASE_SECONDS,
            )
            if slot_row is None:
                rate_limit_reason = "source_rate_limited"
            else:
                slot = int(slot_row["slot_id"])
                async with connection.transaction():
                    minute_count = await connection.fetchval(
                        """INSERT INTO worldpop_api_request_windows
                           (period, window_start, request_count)
                       VALUES (
                           'minute',
                           date_trunc('minute', CURRENT_TIMESTAMP AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',
                           1
                       )
                       ON CONFLICT (period, window_start) DO UPDATE
                       SET request_count = worldpop_api_request_windows.request_count + 1
                       RETURNING request_count"""
                    )
                    day_count = await connection.fetchval(
                        """INSERT INTO worldpop_api_request_windows
                           (period, window_start, request_count)
                       VALUES (
                           'day',
                           date_trunc('day', CURRENT_TIMESTAMP AT TIME ZONE 'UTC') AT TIME ZONE 'UTC',
                           1
                       )
                       ON CONFLICT (period, window_start) DO UPDATE
                       SET request_count = worldpop_api_request_windows.request_count + 1
                       RETURNING request_count"""
                    )
                    if day_count == 1:
                        await connection.execute(
                            """DELETE FROM worldpop_api_request_windows
                               WHERE window_start < CURRENT_TIMESTAMP - INTERVAL '3 days'"""
                        )
                if (
                    minute_count > WORLDPOP_PROVIDER_MINUTE_BUDGET
                    or day_count > WORLDPOP_PROVIDER_DAILY_BUDGET
                ):
                    rate_limit_reason = "source_rate_limited"
        yield rate_limit_reason
    finally:
        if slot is not None:
            try:
                async with pool.acquire(timeout=2.0) as connection:
                    await connection.execute(
                        """UPDATE worldpop_api_request_slots
                           SET lease_owner = NULL, lease_until = NULL
                           WHERE slot_id = $1 AND lease_owner = $2""",
                        slot,
                        owner,
                    )
            except Exception:
                # The lease expires automatically if release cannot reach Postgres.
                log.debug("WorldPop API slot release failed", exc_info=True)


def _unavailable(reason: str) -> dict[str, Any]:
    return {
        "available": False,
        "status": "unavailable",
        "reason": reason,
        "source": "WorldPop API",
        "source_url": WORLDPOP_API_DOCS_URL,
        "dataset_version": WORLDPOP_DATASET_VERSION,
        "data_year": WORLDPOP_DATA_YEAR,
        "license": WORLDPOP_LICENSE,
    }


def _geometry_vertex_count(geometry: dict[str, Any]) -> int:
    geometry_type = geometry.get("type")
    if geometry_type not in {"Polygon", "MultiPolygon"}:
        raise ValueError("unsupported_geometry_type")
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list):
        raise ValueError("invalid_geometry")
    count = 0

    def visit(value: Any) -> None:
        nonlocal count
        if not isinstance(value, list):
            raise ValueError("invalid_geometry")
        if len(value) >= 2 and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value[:2]):
            longitude, latitude = float(value[0]), float(value[1])
            if not math.isfinite(longitude) or not math.isfinite(latitude):
                raise ValueError("invalid_geometry")
            if not -180 <= longitude <= 180 or not -90 <= latitude <= 90:
                raise ValueError("invalid_geometry")
            count += 1
            if count > MAX_GEOMETRY_VERTICES:
                raise ValueError("geometry_too_complex")
            return
        for item in value:
            visit(item)

    visit(coordinates)
    if count < 4:
        raise ValueError("invalid_geometry")
    return count


def _normalise_geometry(geometry: dict[str, Any]) -> dict[str, Any]:
    _geometry_vertex_count(geometry)
    # Strip extra geometry metadata; WorldPop accepts a GeoJSON geometry and
    # only coordinates plus type affect the raster count.
    return {"type": geometry["type"], "coordinates": geometry["coordinates"]}


def _cache_key(geometry: dict[str, Any]) -> tuple[str, str]:
    canonical = json.dumps(geometry, sort_keys=True, separators=(",", ":"), allow_nan=False)
    material = f"{WORLDPOP_API_VERSION}|{WORLDPOP_DATASET_VERSION}|{WORLDPOP_DATA_YEAR}|{canonical}"
    return hashlib.sha256(material.encode()).hexdigest(), hashlib.sha256(canonical.encode()).hexdigest()


def _decode_payload(value: Any) -> dict[str, Any] | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    return dict(value) if isinstance(value, dict) and value.get("available") is True else None


async def _get_cache(cache_key: str) -> dict[str, Any] | None:
    now = time.monotonic()
    item = _memory_cache.get(cache_key)
    if item and item[0] > now:
        return {**item[1], "cache_status": "hit"}
    _memory_cache.pop(cache_key, None)
    try:
        from land_registry.database import get_async_db

        row = await get_async_db().fetchrow(
            """SELECT payload FROM worldpop_parcel_population_cache
               WHERE cache_key = $1 AND expires_at > CURRENT_TIMESTAMP""",
            cache_key,
        )
        payload = _decode_payload(row["payload"]) if row else None
        if payload is not None:
            _memory_cache[cache_key] = (now + WORLDPOP_CACHE_DAYS * 86400, payload)
            return {**payload, "cache_status": "hit"}
    except Exception:
        log.debug("WorldPop cache read unavailable", exc_info=True)
    return None


async def _store_cache(cache_key: str, geometry_hash: str, payload: dict[str, Any]) -> None:
    expires_at = datetime.now(UTC).timestamp() + WORLDPOP_CACHE_DAYS * 86400
    if len(_memory_cache) >= 256:
        oldest = min(_memory_cache, key=lambda key: _memory_cache[key][0])
        _memory_cache.pop(oldest, None)
    _memory_cache[cache_key] = (time.monotonic() + WORLDPOP_CACHE_DAYS * 86400, payload)
    try:
        from land_registry.database import get_async_db

        await get_async_db().execute(
            """INSERT INTO worldpop_parcel_population_cache
               (cache_key, geometry_sha256, dataset_version, data_year,
                payload, fetched_at, expires_at)
               VALUES ($1, $2, $3, $4, $5::jsonb, CURRENT_TIMESTAMP,
                       to_timestamp($6))
               ON CONFLICT (cache_key) DO UPDATE SET
                 geometry_sha256 = EXCLUDED.geometry_sha256,
                 dataset_version = EXCLUDED.dataset_version,
                 data_year = EXCLUDED.data_year,
                 payload = EXCLUDED.payload,
                 fetched_at = CURRENT_TIMESTAMP,
                 expires_at = EXCLUDED.expires_at""",
            cache_key,
            geometry_hash,
            str(payload["dataset_version"]),
            int(payload["data_year"]),
            json.dumps(payload, allow_nan=False),
            expires_at,
        )
        await get_async_db().execute(
            """DELETE FROM worldpop_parcel_population_cache
               WHERE cache_key IN (
                   SELECT cache_key FROM worldpop_parcel_population_cache
                   WHERE expires_at <= CURRENT_TIMESTAMP LIMIT 100
               )"""
        )
    except Exception:
        log.debug("WorldPop cache write unavailable", exc_info=True)


async def _lock_for(cache_key: str) -> asyncio.Lock:
    async with _lock_guard:
        lock = _request_locks.get(cache_key)
        if lock is not None:
            return lock
        if len(_request_locks) >= 256:
            for old_key, old_lock in list(_request_locks.items()):
                if not old_lock.locked():
                    _request_locks.pop(old_key, None)
                    if len(_request_locks) < 192:
                        break
        lock = asyncio.Lock()
        _request_locks[cache_key] = lock
        return lock


def _result_from_api(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    try:
        total = float(payload["total_population"])
        area = float(payload["area_km2"])
        density = float(payload["population_density"])
    except (KeyError, TypeError, ValueError):
        return None
    if any(not math.isfinite(value) for value in (total, area, density)) or total < 0 or area <= 0 or density < 0:
        return None
    data_year = payload.get("data_year")
    source_version = payload.get("data_source")
    try:
        data_year = int(data_year)
    except (TypeError, ValueError):
        return None
    if data_year != WORLDPOP_DATA_YEAR or not isinstance(source_version, str) or "R2025A" not in source_version:
        return None
    return {
        "available": True,
        "status": "modelled_estimate",
        "population_estimate": total,
        "area_km2": area,
        "population_density_per_km2": density,
        "data_year": data_year,
        "dataset_version": source_version,
        "source": "WorldPop API",
        "source_url": WORLDPOP_API_DOCS_URL,
        "license": WORLDPOP_LICENSE,
        "attribution": "WorldPop API · api.worldpop.org/v3 · CC BY 4.0",
        "spatial_resolution": "WorldPop Global2 modelled 100 m grid; polygon aggregate",
        "match_method": "WorldPop population-in-area polygon aggregation",
        "confidence": {
            "available": False,
            "reason": "source_does_not_publish_parcel_level_confidence_interval",
        },
        "method_note": (
            "Modelled population aggregated from intersecting 100 m grid cells; this is not a census of parcel occupants. "
            "WorldPop does not return a parcel-specific confidence interval for this count."
        ),
    }


async def estimate_parcel_population(geometry: dict[str, Any] | None) -> dict[str, Any]:
    """Return a cached WorldPop polygon count, or a structured unavailable state."""
    if not isinstance(geometry, dict):
        return _unavailable("parcel_geometry_unavailable")
    try:
        geojson = _normalise_geometry(geometry)
        cache_key, geometry_hash = _cache_key(geojson)
    except (ValueError, TypeError, KeyError):
        return _unavailable("parcel_geometry_invalid_or_too_complex")

    cached = await _get_cache(cache_key)
    if cached is not None:
        return cached
    lock = await _lock_for(cache_key)
    async with lock:
        cached = await _get_cache(cache_key)
        if cached is not None:
            return cached
        try:
            async with _worldpop_api_slot() as rate_limit_reason:
                if rate_limit_reason:
                    return _unavailable(rate_limit_reason)
                try:
                    async with httpx.AsyncClient(timeout=WORLDPOP_TIMEOUT_SECONDS) as client:
                        response = await asyncio.wait_for(
                            client.post(
                                WORLDPOP_API_URL,
                                json={"geojson": geojson, "year": WORLDPOP_DATA_YEAR},
                                headers={"Accept": "application/json"},
                            ),
                            timeout=WORLDPOP_REQUEST_WALL_TIMEOUT_SECONDS,
                        )
                    if response.status_code == 429:
                        return _unavailable("source_rate_limited")
                    response.raise_for_status()
                    result = _result_from_api(response.json())
                except Exception as exc:
                    log.info("WorldPop parcel lookup unavailable (%s)", type(exc).__name__)
                    return _unavailable("source_temporarily_unavailable")
            if result is None:
                return _unavailable("source_data_or_version_unavailable")
        except Exception as exc:
            log.info("WorldPop request coordination unavailable (%s)", type(exc).__name__)
            return _unavailable("source_temporarily_unavailable")
        await _store_cache(cache_key, geometry_hash, result)
        return {**result, "cache_status": "miss", "fetched_at": datetime.now(UTC).isoformat()}


__all__ = ["estimate_parcel_population"]
