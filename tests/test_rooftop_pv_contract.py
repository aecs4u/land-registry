"""Contracts for source-backed, assumption-transparent rooftop screening."""

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
import httpx
import respx

from land_registry import rooftop_pv
from land_registry import stats_service


PARCEL = {
    "type": "Feature",
    "properties": {"municipality_code": "G273", "region": "Sicilia"},
    "geometry": {"type": "Polygon", "coordinates": []},
}
FOOTPRINT = {
    "osm_type": "way",
    "osm_id": "123",
    "footprint_area_sqm": 100,
    "latitude": 38.12,
    "longitude": 13.36,
}
FOOTPRINT_META = {
    "available": True,
    "dataset_version": "geofabrik-2026-12-01",
    "updated_at": "2026-12-02T00:00:00+00:00",
    "building_count": 1,
    "truncated": False,
}


def _provider_slot(monkeypatch, unavailable_reason=None):
    """Stand in for the database-backed PVGIS request coordinator."""

    @asynccontextmanager
    async def slot():
        yield unavailable_reason

    monkeypatch.setattr(rooftop_pv, "_pvgis_api_slot", slot)


@pytest.mark.asyncio
async def test_rooftop_screening_reports_bounded_assumptions_and_provenance(monkeypatch):
    municipality_lookup = AsyncMock(return_value={"region": "Sicilia"})
    footprint_lookup = AsyncMock(return_value=([FOOTPRINT], FOOTPRINT_META))
    monkeypatch.setattr(stats_service, "aget_municipality_by_cadastral_code", municipality_lookup)
    monkeypatch.setattr(rooftop_pv, "_footprints", footprint_lookup)

    async def pvgis_yield(_latitude, _longitude, aspect):
        value = 1000 if aspect == 90 else 1200
        return {
            "annual_yield_kwh_per_kwp": value,
            "model": "PVGIS 5_3/PVGIS-SARAH3",
            "stale": False,
        }

    monkeypatch.setattr(rooftop_pv, "_pvgis_yield", pvgis_yield)

    result = await rooftop_pv.aget_rooftop_solar("G273_000900.1", parcel=PARCEL)

    assert result["available"] is True
    assert result["source"] == rooftop_pv.OSM_SOURCE
    assert result["dataset_version"] == "geofabrik-2026-12-01"
    assert result["coverage_status"] == "unknown"
    assert result["assumptions"]["economic_assumption_set_version"] == "rooftop-screening-v1"
    assert result["assumptions"]["economic_assumption_reference_date"] == "2026-12-05"

    building = result["data"]["buildings"][0]
    assert building["capacity_range_kwp"] == {"min": 8.1, "max": 13.0}
    assert building["annual_yield_kwh_per_kwp"] == {"min": 1000.0, "max": 1200.0}
    assert building["annual_yield_range_kwh"] == {"min": 8100, "max": 15600}
    assert building["orientation_observed"] is False
    assert building["roof_orientation"]["value"] is None
    assert "not measured" in building["orientation_basis"]
    assert result["data"]["total"]["annual_production_kwh"] == {"min": 8100, "max": 15600}
    municipality_lookup.assert_awaited_once_with("G273")
    footprint_lookup.assert_awaited_once_with(PARCEL, 19)


@pytest.mark.asyncio
async def test_pvgis_failure_keeps_osm_footprints_but_marks_estimate_unavailable(monkeypatch):
    monkeypatch.setattr(
        stats_service,
        "aget_municipality_by_cadastral_code",
        AsyncMock(return_value={"region": "Sicilia"}),
    )
    monkeypatch.setattr(rooftop_pv, "_footprints", AsyncMock(return_value=([FOOTPRINT], FOOTPRINT_META)))
    monkeypatch.setattr(rooftop_pv, "_pvgis_yield", AsyncMock(return_value=None))

    result = await rooftop_pv.aget_rooftop_solar("G273_000900.1", parcel=PARCEL)

    assert result["available"] is False
    assert result["reason"] == "pvgis_unavailable"
    assert result["data"]["building_count"] == 1
    assert result["data"]["included_building_count"] == 0
    assert result["data"]["buildings"][0]["reason"] == "pvgis_unavailable"


@pytest.mark.asyncio
async def test_rooftop_screening_does_not_query_footprints_without_region(monkeypatch):
    monkeypatch.setattr(
        stats_service,
        "aget_municipality_by_cadastral_code",
        AsyncMock(return_value=None),
    )
    footprint_lookup = AsyncMock()
    monkeypatch.setattr(rooftop_pv, "_footprints", footprint_lookup)

    parcel_without_region = {
        **PARCEL,
        "properties": {"municipality_code": "G273"},
    }
    result = await rooftop_pv.aget_rooftop_solar("G273_000900.1", parcel=parcel_without_region)

    assert result["available"] is False
    assert result["reason"] == "region_unavailable"
    footprint_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_pvgis_success_records_query_parameters_and_caches_the_result(monkeypatch):
    _provider_slot(monkeypatch)
    cache_lookup = AsyncMock(return_value=None)
    cache_store = AsyncMock()
    monkeypatch.setattr(rooftop_pv, "_cached_yield", cache_lookup)
    monkeypatch.setattr(rooftop_pv, "_store_yield", cache_store)

    with respx.mock(assert_all_called=True) as router:
        route = router.get(rooftop_pv.PVGIS_SOURCE_URL).mock(return_value=httpx.Response(
            200,
            json={"outputs": {"totals": {"fixed": {"E_y": 1450.0}}}},
        ))
        result = await rooftop_pv._pvgis_yield(38.12, 13.36, 90.0)

    assert result["annual_yield_kwh_per_kwp"] == 1450.0
    assert result["cache_status"] == "miss"
    assert result["stale"] is False
    assert route.calls[0].request.url.params["raddatabase"] == rooftop_pv.PVGIS_MODEL
    assert route.calls[0].request.url.params["aspect"] == "90.0"
    cache_key, _parameters = rooftop_pv._cache_key(38.12, 13.36, 90.0)
    cache_lookup.assert_awaited_once_with(cache_key)
    cache_store.assert_awaited_once()


@pytest.mark.asyncio
async def test_pvgis_outage_leaves_building_screening_unavailable(monkeypatch):
    _provider_slot(monkeypatch)
    cache_lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(rooftop_pv, "_cached_yield", cache_lookup)
    cache_store = AsyncMock()
    monkeypatch.setattr(rooftop_pv, "_store_yield", cache_store)

    with respx.mock(assert_all_called=True) as router:
        router.get(rooftop_pv.PVGIS_SOURCE_URL).mock(return_value=httpx.Response(503))
        result = await rooftop_pv._pvgis_yield(38.12, 13.36, 0.0)

    assert result is None
    cache_lookup.assert_awaited_once()
    cache_store.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["provider_busy", "provider_rate_limited"])
async def test_pvgis_is_not_called_without_a_request_slot(monkeypatch, reason):
    _provider_slot(monkeypatch, reason)
    monkeypatch.setattr(rooftop_pv, "_cached_yield", AsyncMock(return_value=None))

    with respx.mock(assert_all_called=False) as router:
        route = router.get(rooftop_pv.PVGIS_SOURCE_URL)
        result = await rooftop_pv._pvgis_yield(38.12, 13.36, 0.0)

    assert result is None
    assert not route.called
