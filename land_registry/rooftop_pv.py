"""Per-building rooftop PV screening from source-owned OSM footprints and PVGIS.

OSM building polygons do not describe roof planes, pitch, azimuth, shading or
structural capacity. This module therefore reports a transparent screening
range from clipped footprint area and explicitly assumed module/layout
parameters. It never labels an assumed orientation as observed roof geometry.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import httpx

from aecs4u_stats.buildings.config import normalize_region_code, region_name

log = logging.getLogger(__name__)

PVGIS_API_VERSION = "5_3"
PVGIS_MODEL = "PVGIS-SARAH3"
PVGIS_SOURCE_URL = "https://re.jrc.ec.europa.eu/api/v5_3/PVcalc"
OSM_SOURCE = "OpenStreetMap contributors via Geofabrik"
OSM_SOURCE_URL = "https://download.geofabrik.de/europe/italy.html"
OSM_LICENSE = "Open Database License (ODbL) 1.0"
OSM_LICENSE_URL = "https://www.openstreetmap.org/copyright"

# These are declared project screening assumptions, not facts inferred from
# OSM. The service returns both ends and carries these values with each result.
USABLE_AREA_FRACTION = (0.45, 0.65)
MODULE_POWER_KWP_PER_SQM = (0.18, 0.20)
REFERENCE_TILT_DEGREES = 30.0
REFERENCE_LOSS_PERCENT = 14.0
PVGIS_TIMEOUT_SECONDS = 9.0
PVGIS_REQUEST_WALL_TIMEOUT_SECONDS = 12.0
PVGIS_CACHE_DAYS = 30
PVGIS_STALE_MAX_DAYS = 90
MAX_BUILDINGS_PER_PARCEL = 8
_pvgis_semaphore = asyncio.Semaphore(3)
# PVGIS 5.3 documents 30 API calls/second per source IP. Keep this app below
# that shared-IP limit and coordinate active work across Cloud Run instances.
PVGIS_PROVIDER_PER_SECOND_BUDGET = 20
PVGIS_PROVIDER_BURST_CAPACITY = 5
PVGIS_PROVIDER_CONCURRENCY_LIMIT = 6
PVGIS_PROVIDER_SLOT_LEASE_SECONDS = 30
PVGIS_ORIENTATION_SCENARIOS = (
    ("east", "east_facing_screening", -90.0),
    ("south", "south_facing_reference", 0.0),
    ("west", "west_facing_screening", 90.0),
)

_ROOF_ASSUMPTIONS = {
    "usable_area_fraction": list(USABLE_AREA_FRACTION),
    "module_power_kwp_per_sqm": list(MODULE_POWER_KWP_PER_SQM),
    "method": "clipped OSM footprint area × usable-area fraction × module power density",
    "tilt_degrees": REFERENCE_TILT_DEGREES,
    "orientation_scenarios": [
        {"orientation": orientation, "label": label, "aspect_degrees": aspect}
        for orientation, label, aspect in PVGIS_ORIENTATION_SCENARIOS
    ],
    "loss_percent": REFERENCE_LOSS_PERCENT,
    "technology": "crystSi",
    "installation_cost_eur_per_kwp": 1200.0,
    "electricity_price_eur_per_kwh": 0.30,
    "export_price_eur_per_kwh": 0.08,
    "self_consumption_pct": 40.0,
    "annual_maintenance_cost_eur_per_kwp": 15.0,
    "annual_degradation_pct": 0.5,
    "discount_rate_pct": 4.0,
    "lifetime_years": 20,
    "economic_scope": "illustrative pre-tax screening assumptions; not a quote or tariff forecast",
    "economic_assumption_source": "Land Registry illustrative defaults based on SolarScenarioAssumptions in land_registry/solar_economics.py; not current market prices or tariff forecasts",
    "economic_assumption_set_version": "rooftop-screening-v1",
    "economic_assumption_reference_date": "2026-12-05",
    "replacement_assumption": "No inverter or module replacement costs are included.",
}


@asynccontextmanager
async def _pvgis_api_slot():
    """Reserve shared per-IP request budget and an in-flight PVGIS slot.

    Database coordination is completed before opening the HTTP request so the
    connection is not held while PVGIS computes. If coordination is unavailable,
    callers fail closed and may use their stale cache entry.
    """
    from land_registry.database import get_async_db

    pool = await get_async_db().get_pool()
    owner = uuid4()
    slot = None
    unavailable_reason = None
    try:
        async with pool.acquire(timeout=2.0) as connection:
            slot_row = await connection.fetchrow(
                """WITH candidate AS (
                       SELECT slot_id
                       FROM pvgis_api_request_slots
                       WHERE lease_until IS NULL OR lease_until <= CURRENT_TIMESTAMP
                       ORDER BY slot_id
                       FOR UPDATE SKIP LOCKED
                       LIMIT 1
                   )
                   UPDATE pvgis_api_request_slots AS available
                   SET lease_owner = $1,
                       lease_until = CURRENT_TIMESTAMP + ($2::int * INTERVAL '1 second')
                   FROM candidate
                   WHERE available.slot_id = candidate.slot_id
                   RETURNING available.slot_id""",
                owner,
                PVGIS_PROVIDER_SLOT_LEASE_SECONDS,
            )
            if slot_row is None:
                unavailable_reason = "provider_busy"
            else:
                slot = int(slot_row["slot_id"])
                async with connection.transaction():
                    budget_row = await connection.fetchrow(
                        """WITH refilled AS (
                               SELECT budget_key,
                                      LEAST(
                                          $1::numeric,
                                          token_balance + GREATEST(
                                              0::numeric,
                                              EXTRACT(EPOCH FROM (clock_timestamp() - updated_at))::numeric * $2::numeric
                                          )
                                      ) AS available_tokens
                               FROM pvgis_api_request_budget
                               WHERE budget_key = TRUE
                               FOR UPDATE
                           )
                           UPDATE pvgis_api_request_budget AS budget
                           SET token_balance = CASE
                                   WHEN refilled.available_tokens >= 1
                                       THEN refilled.available_tokens - 1
                                   ELSE refilled.available_tokens
                               END,
                               updated_at = clock_timestamp()
                           FROM refilled
                           WHERE budget.budget_key = refilled.budget_key
                           RETURNING refilled.available_tokens >= 1 AS allowed""",
                        PVGIS_PROVIDER_BURST_CAPACITY,
                        PVGIS_PROVIDER_PER_SECOND_BUDGET,
                    )
                    if budget_row is None or not budget_row["allowed"]:
                        unavailable_reason = "provider_rate_limited"
        yield unavailable_reason
    finally:
        if slot is not None:
            try:
                async with pool.acquire(timeout=2.0) as connection:
                    await connection.execute(
                        """UPDATE pvgis_api_request_slots
                           SET lease_owner = NULL, lease_until = NULL
                           WHERE slot_id = $1 AND lease_owner = $2""",
                        slot,
                        owner,
                    )
            except Exception:
                # The lease expires automatically if release cannot reach Postgres.
                log.debug("PVGIS API slot release failed", exc_info=True)


def _cache_key(latitude: float, longitude: float, aspect: float) -> tuple[str, dict[str, Any]]:
    parameters = {
        "api_version": PVGIS_API_VERSION,
        "raddatabase": PVGIS_MODEL,
        "latitude": round(latitude, 5),
        "longitude": round(longitude, 5),
        "peakpower_kw": 1.0,
        "pvtechchoice": _ROOF_ASSUMPTIONS["technology"],
        "loss_percent": REFERENCE_LOSS_PERCENT,
        "angle_degrees": REFERENCE_TILT_DEGREES,
        "aspect_degrees": float(aspect),
        "mountingplace": "building",
        "outputformat": "json",
    }
    raw = json.dumps(parameters, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest(), parameters


async def _cached_yield(cache_key: str) -> dict[str, Any] | None:
    try:
        from land_registry.database import get_async_db

        row = await get_async_db().fetchrow(
            """SELECT payload, fetched_at, expires_at,
                      expires_at > CURRENT_TIMESTAMP AS is_fresh
               FROM pvgis_rooftop_cache
               WHERE cache_key = $1
                 AND fetched_at >= CURRENT_TIMESTAMP - ($2::int * INTERVAL '1 day')""",
            cache_key,
            PVGIS_STALE_MAX_DAYS,
        )
    except Exception:
        log.debug("PVGIS cache read unavailable", exc_info=True)
        return None
    if row is None:
        return None
    payload = row["payload"]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    result = dict(payload) if isinstance(payload, dict) else None
    if result is not None:
        result["cache_fetched_at"] = row["fetched_at"].isoformat() if row["fetched_at"] else None
        result["cache_expires_at"] = row["expires_at"].isoformat() if row["expires_at"] else None
        result["stale"] = not bool(row["is_fresh"])
    return result


async def _store_yield(cache_key: str, parameters: dict[str, Any], result: dict[str, Any]) -> None:
    try:
        from land_registry.database import get_async_db

        db = get_async_db()
        await db.execute(
            """INSERT INTO pvgis_rooftop_cache
               (cache_key, latitude, longitude, tilt_degrees, azimuth_degrees,
                model_version, parameters, payload, fetched_at, expires_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8::jsonb,
                       CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + $9::interval)
               ON CONFLICT (cache_key) DO UPDATE SET
                 parameters = EXCLUDED.parameters, payload = EXCLUDED.payload,
                 fetched_at = CURRENT_TIMESTAMP, expires_at = EXCLUDED.expires_at""",
            cache_key,
            parameters["latitude"],
            parameters["longitude"],
            parameters["angle_degrees"],
            parameters["aspect_degrees"],
            f"PVGIS {PVGIS_API_VERSION}/{PVGIS_MODEL}",
            json.dumps(parameters),
            json.dumps(result),
            f"{PVGIS_CACHE_DAYS} days",
        )
    except Exception:
        log.debug("PVGIS cache write unavailable", exc_info=True)


async def _pvgis_yield(latitude: float, longitude: float, aspect: float) -> dict[str, Any] | None:
    key, parameters = _cache_key(latitude, longitude, aspect)
    cached = await _cached_yield(key)
    if cached is not None and not cached.get("stale"):
        return {**cached, "cache_status": "hit", "stale": False}

    query = {
        "lat": parameters["latitude"],
        "lon": parameters["longitude"],
        "peakpower": parameters["peakpower_kw"],
        "pvtechchoice": parameters["pvtechchoice"],
        "loss": parameters["loss_percent"],
        "angle": parameters["angle_degrees"],
        "aspect": parameters["aspect_degrees"],
        "mountingplace": parameters["mountingplace"],
        "raddatabase": parameters["raddatabase"],
        "outputformat": "json",
    }
    try:
        async with _pvgis_semaphore:
            async with _pvgis_api_slot() as unavailable_reason:
                if unavailable_reason:
                    if cached is not None:
                        return {**cached, "cache_status": "stale_fallback", "stale": True}
                    return None
                async with httpx.AsyncClient(timeout=PVGIS_TIMEOUT_SECONDS) as client:
                    response = await asyncio.wait_for(
                        client.get(PVGIS_SOURCE_URL, params=query),
                        timeout=PVGIS_REQUEST_WALL_TIMEOUT_SECONDS,
                    )
                    response.raise_for_status()
                    payload = response.json()
        annual = float(payload["outputs"]["totals"]["fixed"]["E_y"])
        if not math.isfinite(annual) or annual <= 0:
            raise ValueError("PVGIS returned no positive annual energy")
        result = {
            "annual_yield_kwh_per_kwp": round(annual, 2),
            "model": f"PVGIS {PVGIS_API_VERSION}/{PVGIS_MODEL}",
            "source_url": PVGIS_SOURCE_URL,
            "queried_at": datetime.now(UTC).isoformat(),
            "assumed_tilt_degrees": parameters["angle_degrees"],
            "assumed_aspect_degrees": parameters["aspect_degrees"],
        }
        await _store_yield(key, parameters, result)
        return {**result, "cache_status": "miss", "stale": False}
    except Exception as exc:
        log.info("PVGIS rooftop lookup unavailable (%s)", type(exc).__name__)
        if cached is not None:
            return {**cached, "cache_status": "stale_fallback", "stale": True}
        return None


async def _footprints(parcel: dict[str, Any], region: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    geometry = parcel.get("geometry")
    if not isinstance(geometry, dict):
        return [], {"available": False, "reason": "parcel_geometry_unavailable"}
    table = f'r{region:02d}__osm_buildings'
    query = f"""WITH parcel AS (
           SELECT ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON($1), 4326), 3035) AS geom
         ), matches AS (
           SELECT b.osm_type::text AS osm_type, b.osm_id::text AS osm_id,
                  ST_Intersection(b.geom, p.geom) AS clipped_geom,
                  ST_PointOnSurface(b.geom) AS source_point
           FROM public."{table}" AS b CROSS JOIN parcel AS p
           WHERE b.geom && p.geom AND ST_Intersects(b.geom, p.geom)
         )
         SELECT osm_type, osm_id, ST_Area(clipped_geom) AS footprint_area_sqm,
                ST_Y(ST_Transform(source_point, 4326)) AS latitude,
                ST_X(ST_Transform(source_point, 4326)) AS longitude,
                COUNT(*) OVER() AS total_building_count
         FROM matches
         WHERE ST_Area(clipped_geom) > 1
         ORDER BY ST_Area(clipped_geom) DESC, osm_type, osm_id
         LIMIT $2"""
    from land_registry import stats_service

    source = await stats_service._get_async_postgres_source()
    if source is None:
        return [], {"available": False, "reason": "buildings_source_unavailable"}
    try:
        rows = await asyncio.wait_for(
            source._fetch(query, (json.dumps(geometry), MAX_BUILDINGS_PER_PARCEL), database="buildings"),
            timeout=8,
        )
        metadata = await asyncio.wait_for(
            source._fetchrow(
                f'SELECT source_version, imported_at FROM public."r{region:02d}___provenance" LIMIT 1',
                database="buildings",
            ),
            timeout=4,
        )
    except Exception as exc:
        log.info("OSM rooftop-footprint query unavailable (%s)", type(exc).__name__)
        return [], {"available": False, "reason": "buildings_query_failed"}
    total = int(rows[0]["total_building_count"]) if rows else 0
    provenance = {
        "dataset_version": metadata["source_version"] if metadata else None,
        "updated_at": metadata["imported_at"].isoformat() if metadata and metadata["imported_at"] else None,
        "building_count": total,
        "returned_count": len(rows),
        "truncated": total > len(rows),
    }
    if not rows:
        return [], {"available": True, **provenance}
    return [dict(row) for row in rows], {"available": True, **provenance}


async def aget_rooftop_solar(
    national_reference: str,
    feature_id: int | None = None,
    *,
    parcel: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return bounded building-level PV screening with source and assumptions."""
    from land_registry import stats_service

    reference = str(national_reference or "").strip()
    if parcel is None:
        if feature_id is not None:
            from land_registry.map_layers import get_map_layer_source

            source = get_map_layer_source()
            if not source.available:
                return {"available": False, "reason": "canonical_parcel_source_unavailable"}
            parcel = await source.read_feature_by_reference(
                "cadastral-parcels", reference, feature_id=feature_id
            )
        else:
            parcel = await asyncio.to_thread(stats_service.get_parcel_by_reference, reference)
    if not isinstance(parcel, dict):
        return {"available": False, "reason": "parcel_not_found"}

    props = parcel.get("properties") or {}
    municipality_code = str(props.get("municipality_code") or reference.split("_", 1)[0]).strip().upper()
    municipality = await stats_service.aget_municipality_by_cadastral_code(municipality_code)
    region_value = (municipality or {}).get("region") or props.get("region") or props.get("REGIONE") or props.get("region_name")
    if not region_value:
        return {"available": False, "reason": "region_unavailable"}
    try:
        region = normalize_region_code(region_value)
    except (TypeError, ValueError):
        return {"available": False, "reason": "region_unavailable"}

    footprints, footprint_meta = await _footprints(parcel, region)
    common = {
        "source": OSM_SOURCE,
        "source_url": OSM_SOURCE_URL,
        "license": OSM_LICENSE,
        "terms_url": OSM_LICENSE_URL,
        "attribution": "© OpenStreetMap contributors",
        "dataset_version": footprint_meta.get("dataset_version"),
        "updated_at": footprint_meta.get("updated_at"),
        "spatial_resolution": "mapped OSM building footprints",
        "match_method": "parcel geometry intersection; building area clipped to parcel",
        "coverage_status": "unknown",
        "region_code": region,
        "region_name": region_name(region),
        "assumptions": {
            **_ROOF_ASSUMPTIONS,
            "applied_at": datetime.now(UTC).date().isoformat(),
        },
    }
    if footprint_meta.get("available") is not True:
        return {**common, "available": False, "reason": footprint_meta.get("reason", "buildings_source_unavailable")}
    if not footprints:
        return {**common, "available": False, "reason": "no_matching_buildings", "data": {"buildings": [], **footprint_meta}}

    from land_registry.solar_economics import SolarScenarioAssumptions, calculate_economics

    economics_assumptions = SolarScenarioAssumptions(
        installation_cost_eur_per_kwp=_ROOF_ASSUMPTIONS["installation_cost_eur_per_kwp"],
        electricity_price_eur_per_kwh=_ROOF_ASSUMPTIONS["electricity_price_eur_per_kwh"],
        export_price_eur_per_kwh=_ROOF_ASSUMPTIONS["export_price_eur_per_kwh"],
        self_consumption_fraction=_ROOF_ASSUMPTIONS["self_consumption_pct"] / 100,
        annual_maintenance_cost_eur_per_kwp=_ROOF_ASSUMPTIONS["annual_maintenance_cost_eur_per_kwp"],
        annual_degradation_rate=_ROOF_ASSUMPTIONS["annual_degradation_pct"] / 100,
        discount_rate=_ROOF_ASSUMPTIONS["discount_rate_pct"] / 100,
        lifetime_years=_ROOF_ASSUMPTIONS["lifetime_years"],
    )
    semaphore = asyncio.Semaphore(4)

    async def enrich_building(item: dict[str, Any]) -> dict[str, Any]:
        try:
            area = float(item["footprint_area_sqm"])
            latitude = float(item["latitude"])
            longitude = float(item["longitude"])
        except (KeyError, TypeError, ValueError):
            return {"id": f"{item.get('osm_type')}:{item.get('osm_id')}", "available": False, "reason": "invalid_footprint_geometry"}
        capacity_min = area * USABLE_AREA_FRACTION[0] * MODULE_POWER_KWP_PER_SQM[0]
        capacity_max = area * USABLE_AREA_FRACTION[1] * MODULE_POWER_KWP_PER_SQM[1]
        async with semaphore:
            scenario_results = await asyncio.gather(*(
                _pvgis_yield(latitude, longitude, aspect)
                for _, _, aspect in PVGIS_ORIENTATION_SCENARIOS
            ))
        if any(result is None for result in scenario_results):
            return {
                "id": f"{item.get('osm_type')}:{item.get('osm_id')}",
                "building_id": f"{item.get('osm_type')}:{item.get('osm_id')}",
                "available": False,
                "reason": "pvgis_unavailable",
                "footprint_area_sqm": round(area, 2),
                "status": "unavailable",
            }
        pvgis_scenarios = {
            label: {**result, "orientation": label, "assumed_aspect_degrees": aspect}
            for (label, _, aspect), result in zip(PVGIS_ORIENTATION_SCENARIOS, scenario_results, strict=True)
            if result is not None
        }
        ranked_scenarios = sorted(
            pvgis_scenarios.values(),
            key=lambda scenario: float(scenario["annual_yield_kwh_per_kwp"]),
        )
        low_yield_scenario, high_yield_scenario = ranked_scenarios[0], ranked_scenarios[-1]
        yield_min = float(low_yield_scenario["annual_yield_kwh_per_kwp"])
        yield_max = float(high_yield_scenario["annual_yield_kwh_per_kwp"])
        low_economics, method = calculate_economics(yield_min, capacity_min, economics_assumptions)
        high_economics, _ = calculate_economics(yield_max, capacity_max, economics_assumptions)
        return {
            "id": f"{item.get('osm_type')}:{item.get('osm_id')}",
            "building_id": f"{item.get('osm_type')}:{item.get('osm_id')}",
            "osm_type": item.get("osm_type"),
            "osm_id": item.get("osm_id"),
            "available": True,
            "footprint_area_sqm": round(area, 2),
            "capacity_range_kwp": {"min": round(capacity_min, 2), "max": round(capacity_max, 2)},
            "annual_yield_range_kwh": {
                "min": round(capacity_min * yield_min),
                "max": round(capacity_max * yield_max),
            },
            "annual_yield_kwh_per_kwp": {"min": round(yield_min, 1), "max": round(yield_max, 1)},
            "roof_orientation": {
                "value": None,
                "basis": "East-, south- and west-facing scenarios; roof orientation not observed",
            },
            "orientation_basis": "PVGIS east, south and west orientation scenarios are assumptions, not measured roof planes",
            "assumptions": [
                "45–65% of clipped footprint area treated as usable for module layout",
                "0.18–0.20 kWp per usable square metre",
                "30° tilt, 14% system losses, crystalline silicon",
                "Illustrative 20-year economic assumptions; not a current quote or tariff forecast",
            ],
            "uncertainty": [
                "OSM footprint completeness is unknown",
                "Roof pitch, orientation, shading, obstructions and structural capacity are not observed",
                "PVGIS east, south and west scenarios do not cover every possible roof plane",
            ],
            "orientation_observed": False,
            "pvgis_cache_status": "stale_fallback" if any(
                scenario.get("stale") for scenario in pvgis_scenarios.values()
            ) else "fresh",
            "assumed_location": {"latitude": round(latitude, 5), "longitude": round(longitude, 5), "method": "point on source OSM footprint"},
            "capacity_kwp": {"min": round(capacity_min, 2), "max": round(capacity_max, 2)},
            "annual_production_kwh": {
                "min": round(capacity_min * yield_min),
                "max": round(capacity_max * yield_max),
            },
            "economics": {
                "installation_cost_eur": {"min": round(float(low_economics["installation_cost_eur"])), "max": round(float(high_economics["installation_cost_eur"]))},
                "npv_eur": {"min": round(float(low_economics["npv_eur"])), "max": round(float(high_economics["npv_eur"]))},
                "lcoe_eur_per_kwh": {"min": round(float(low_economics["lcoe_eur_per_kwh"]), 3), "max": round(float(high_economics["lcoe_eur_per_kwh"]), 3)},
                "simple_payback_years": {"min": low_economics.get("simple_payback_years"), "max": high_economics.get("simple_payback_years")},
                "lifetime_years": _ROOF_ASSUMPTIONS["lifetime_years"],
                "calculation_method": method,
                "cash_flows_low": low_economics.get("cash_flows") or [],
                "cash_flows_high": high_economics.get("cash_flows") or [],
            },
            "pvgis": {
                "orientation_scenarios": pvgis_scenarios,
                "low_yield_scenario": low_yield_scenario,
                "high_yield_scenario": high_yield_scenario,
            },
        }

    buildings = await asyncio.gather(*(enrich_building(item) for item in footprints))
    ready = [item for item in buildings if item.get("available") is True]
    data: dict[str, Any] = {
        "buildings": buildings,
        "building_count": footprint_meta.get("building_count", len(buildings)),
        "returned_count": len(buildings),
        "included_building_count": len(ready),
        "unavailable_building_count": len(buildings) - len(ready),
        "truncated": footprint_meta.get("truncated", False),
        "unclassified_building_count": footprint_meta.get("building_count", len(buildings)),
        "residential_building_count": None,
        "other_building_count": None,
        "assumptions": dict(common["assumptions"]),
    }
    if ready:
        capacity_low = sum(float(item["capacity_range_kwp"]["min"]) for item in ready)
        capacity_high = sum(float(item["capacity_range_kwp"]["max"]) for item in ready)
        production_low = sum(float(item["annual_production_kwh"]["min"]) for item in ready)
        production_high = sum(float(item["annual_production_kwh"]["max"]) for item in ready)
        total_economics_low, _ = calculate_economics(
            production_low / capacity_low,
            capacity_low,
            economics_assumptions,
        )
        total_economics_high, _ = calculate_economics(
            production_high / capacity_high,
            capacity_high,
            economics_assumptions,
        )
        data["total"] = {
            "capacity_kwp": {
                "min": round(capacity_low, 2),
                "max": round(capacity_high, 2),
            },
            "annual_production_kwh": {
                "min": round(production_low),
                "max": round(production_high),
            },
            "economics": {
                "installation_cost_eur": {
                    "min": round(float(total_economics_low["installation_cost_eur"])),
                    "max": round(float(total_economics_high["installation_cost_eur"])),
                },
                "npv_eur": {
                    "min": round(float(total_economics_low["npv_eur"])),
                    "max": round(float(total_economics_high["npv_eur"])),
                },
                "lcoe_eur_per_kwh": {
                    "min": round(float(total_economics_low["lcoe_eur_per_kwh"]), 3),
                    "max": round(float(total_economics_high["lcoe_eur_per_kwh"]), 3),
                },
                "simple_payback_years": {
                    "min": total_economics_low.get("simple_payback_years"),
                    "max": total_economics_high.get("simple_payback_years"),
                },
                "cash_flows_low": total_economics_low.get("cash_flows") or [],
                "cash_flows_high": total_economics_high.get("cash_flows") or [],
            },
        }
    return {
        **common,
        "available": bool(ready),
        "reason": None if ready else "pvgis_unavailable",
        "model_version": f"PVGIS {PVGIS_API_VERSION}/{PVGIS_MODEL}",
        "pvgis_source_url": PVGIS_SOURCE_URL,
        "dataset_version": footprint_meta.get("dataset_version"),
        "data": data,
    }


__all__ = ["aget_rooftop_solar", "PVGIS_API_VERSION", "PVGIS_MODEL"]
