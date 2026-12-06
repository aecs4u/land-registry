"""Contracts for the canonical PostGIS map-layer integration."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from land_registry.map_layers import MAP_LAYERS, PostgresMapLayerSource, get_map_layer
from land_registry.map_layers import _AsyncpgConnectionSource, _asyncpg_sql
from land_registry.routers import enrichment as enrichment_module


API_SOURCE = Path(__file__).parents[1] / "land_registry" / "routers" / "api.py"
FRONTEND_SOURCE = Path(__file__).parents[1] / "land_registry" / "static" / "enrichment-layers.js"


def test_catalog_covers_every_allow_listed_spatial_relation():
    # The catalog reads prepared source relations directly (views for the
    # administrative levels, foreign tables/views for the hazard, EGMS, OMI and solar
    # sources) instead of the former canonical ``facts``/``serving`` relations.
    tables = {layer.table for layer in MAP_LAYERS}
    assert {
        "public.v_ripartizioni_map",
        "public.v_regioni_map",
        "public.v_province_map",
        "public.v_comuni_map",
        "spatial.cadastral_parcel",
        "spatial.cadastral_sheet",
        "public.sezioni_urbane",
        "omi_v2_ref.v_zone_geometry",
        "stats_export.cap_subcomunali",
        "hazards.flood_hazard",
        "hazards.landslide_hazard",
        "hazards.mps04_points",
        "hazards.v_seismic_classification_map",
        "egms.egms_subsidenza",
        "census_sections.sections",
        "spatial.protection_area",
        "lr_map.v_solar_potential_comuni_map",
        "lr_map.v_mef_income_comuni_map",
        "anbsc_v2_ref.v_municipality_map",
        "agenziademanio.v_concession_map_features",
        "anncsu_v2_ref.v_address_map",
        "public.r19__corine_clc2018",
    } == tables


def test_catalog_ids_are_safe_and_have_feature_ids():
    assert len({layer.id for layer in MAP_LAYERS}) == len(MAP_LAYERS)
    for layer in MAP_LAYERS:
        assert layer.id_column in layer.properties
        assert layer.table.replace(".", "").replace("_", "").isalnum()
    assert get_map_layer("cadastral-parcels").coverage == "unknown"
    # Only some municipalities have urban sections: partial, flagged sparse so an empty view is explained.
    assert get_map_layer("urban-sections").coverage == "partial"
    assert get_map_layer("urban-sections").sparse is True
    assert "Only municipalities that have urban sections" in get_map_layer("urban-sections").coverage_note
    assert get_map_layer("maritime-concessions").id_column == "row_id"
    assert get_map_layer("geo-boundaries").role == "admin-substitute"
    assert get_map_layer("geo-boundaries").public()["role"] == "admin-substitute"


def test_heritage_map_layer_filters_to_reviewed_authoritative_records():
    query = PostgresMapLayerSource._query_relation(
        get_map_layer("heritage-protections"), "spatial.protection_area"
    )

    assert "licence_reviewed IS TRUE" in query
    assert "geometry_precision IS NOT NULL" in query
    assert "spatial_relation IN ('contains', 'intersects', 'within_distance')" in query
    assert "lower(trim(source)) IN ('vincoli in rete', 'carta del rischio', 'catalogo generale dei beni culturali')" in query


class _Connection:
    """Records the last asyncpg call; rows are dicts like asyncpg Records."""

    def __init__(self, rows=(), row=None, value=b"mvt"):
        self.rows = list(rows)
        self.row = row
        self.value = value
        self.sql = ""
        self.params = ()

    def _record(self, sql, params):
        self.sql = sql
        self.params = params

    async def fetch(self, sql, *params):
        self._record(sql, params)
        return self.rows

    async def fetchrow(self, sql, *params):
        self._record(sql, params)
        return self.row

    async def fetchval(self, sql, *params):
        self._record(sql, params)
        return self.value


class _ConnectionSource:
    def __init__(self, connection):
        self.connection_value = connection

    @asynccontextmanager
    async def connection(self):
        yield self.connection_value

    async def close(self):
        pass


def _map_source_with_cadastral(connection):
    regional = _ConnectionSource(connection)
    return PostgresMapLayerSource(_ConnectionSource(connection), cadastral_connection_source=regional)



def test_cadastral_catalog_does_not_hardcode_regional_coverage():
    parcels = get_map_layer("cadastral-parcels")
    assert parcels.coverage == "unknown"
    assert parcels.coverage_note == ""
    assert parcels.public()["coverage_bounds"] is None


def test_boundary_tile_joins_unit_name_and_type():
    connection = _Connection()
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    asyncio.run(source.read_mvt("geo-boundaries", 10, 550, 380))

    # One union over the region, province and municipality views; each branch
    # names its own level, so no join to a unit table is needed.
    for view in ("public.v_regioni_map", "public.v_province_map", "public.v_comuni_map"):
        assert view in connection.sql
    for level in ("region", "province", "municipality"):
        assert f"'{level}'::text AS unit_type" in connection.sql
    assert "name AS canonical_name" in connection.sql
    assert "geo.geo_unit" not in connection.sql


def test_exact_reference_search_uses_cadastral_identity_index():
    connection = _Connection(rows=[{"id": 7, "canonical_reference": "L781B016200.14", "national_cadastral_reference": None, "parcel": "14", "sheet": "162", "municipality_id": 11180, "municipality_name": "Verona"}])
    source = _map_source_with_cadastral(connection)

    rows = asyncio.run(source.search_parcels_by_reference("l781b016200.14", 10))

    assert rows[0]["id"] == 7
    assert "substr(md5('cadastral-parcels:'" in connection.sql
    assert "national_cadastral_reference = $2" in connection.sql
    assert "WHERE canonical_reference" not in connection.sql
    assert connection.params == ("L781B016200.14", "L781B016200.14", 10)


def test_geojson_page_uses_offset_and_stable_feature_order():
    connection = _Connection(rows=[])
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    asyncio.run(source.read_geojson("census-sections", (12, 41, 13, 42), 100, offset=200))

    assert 'ORDER BY t."sez21_id"' in connection.sql
    assert "LIMIT $9 OFFSET $10" in connection.sql
    assert connection.params[-2:] == (100, 200)

def test_dbapi_placeholders_translate_to_asyncpg():
    assert _asyncpg_sql("a = %s AND b ILIKE '%%x%%' AND c = %s") == "a = $1 AND b ILIKE '%x%' AND c = $2"


def test_mvt_query_is_allowlisted_and_attribute_bearing():
    connection = _Connection()
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    assert asyncio.run(source.read_mvt("market-zones", 12, 2100, 1500)) == b"mvt"
    assert "omi_v2_ref.v_zone_geometry" in connection.sql
    assert '"zone_code"' in connection.sql
    assert "ST_AsMVT" in connection.sql
    assert "%s" not in connection.sql and "$2::text" in connection.sql
    # Clip and simplify before transforming; no exact intersect on huge polygons.
    assert "ST_ClipByBox2D" in connection.sql and "ST_Intersects" not in connection.sql
    assert "market-zones" in connection.params


def test_mixed_tile_query_avoids_polygon_point_nested_loop():
    """Marker suppression must probe a key set, not the geometry CTE.

    Anti-joining points against the geometry-bearing polygon CTE was planned as
    a nested loop and took ~4s on a dense z7 tile.
    """
    connection = _Connection()
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    assert asyncio.run(source.read_mvt("maritime-concessions", 12, 2190, 1520)) == b"mvt"
    sql = connection.sql
    assert "polygon_keys AS" in sql and "FROM polygon_keys AS p" in sql
    assert "ST_Dimension(p.geom)" not in sql
    # Sub-pixel footprints are dropped remotely, and the cap applies afterwards.
    assert "ST_Area(" in sql
    assert sql.index("WHERE geom IS NOT NULL") < sql.index("LIMIT %s".replace("%s", "$1"))


def test_geojson_query_transforms_projected_census_geometry():
    connection = _Connection(rows=[{
        "sez21_id": 123, "procom": "H501", "cod_reg": "001", "pop21": 100, "fam21": 40,
        "abi21": 30, "edi21": 10, "geometry": '{"type":"Point","coordinates":[12.5,41.9]}',
    }])
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    result = asyncio.run(source.read_geojson("census-sections", (12, 41, 13, 42), 10))

    assert result["features"][0]["id"] == 123
    assert result["features"][0]["properties"]["pop21"] == 100
    assert "32632" in connection.sql
    assert "ST_AsGeoJSON" in connection.sql
    assert all(isinstance(value, float) for value in connection.params[:8])


def test_point_lookup_returns_geojson_feature_from_canonical_source():
    connection = _Connection(row={
        "id": 42,
        "canonical_reference": "C773_002800.29",
        "national_cadastral_reference": "C773_002800.29",
        "parcel": "29",
        "sheet": "28",
        "municipality_id": 7,
        "area_sqm": 123.5,
        "source_release": "2026-01",
        "geometry": '{"type":"Polygon","coordinates":[]}',
    })
    source = _map_source_with_cadastral(connection)

    result = asyncio.run(source.read_feature_at_point("cadastral-parcels", 42.07, 11.85))

    assert result["type"] == "Feature"
    assert result["id"] == 42
    assert result["properties"]["national_cadastral_reference"] == "C773_002800.29"
    assert result["geometry"]["type"] == "Polygon"
    assert "ST_Covers" in connection.sql
    assert connection.params == (11.85, 42.07, 11.85, 42.07)


def test_reference_lookup_returns_geojson_feature_from_canonical_source():
    connection = _Connection(row={
        "id": 42,
        "canonical_reference": "C773_002800.29",
        "national_cadastral_reference": "C773_002800.29",
        "parcel": "29",
        "sheet": "28",
        "municipality_id": 7,
        "area_sqm": 123.5,
        "source_release": "2026-01",
        "geometry": '{"type":"Polygon","coordinates":[]}',
    })
    source = _map_source_with_cadastral(connection)

    result = asyncio.run(source.read_feature_by_reference("cadastral-parcels", "C773_002800.29"))

    assert result["properties"]["canonical_reference"] == "C773_002800.29"
    assert "national_cadastral_reference = $2" in connection.sql
    assert connection.params == ("C773_002800.29", "C773_002800.29")


def test_reference_lookup_uses_primary_key_when_feature_id_is_known():
    connection = _Connection(row={
        "id": 42,
        "canonical_reference": "C773_002800.29",
        "geometry": '{"type":"Polygon","coordinates":[]}',
    })
    source = _map_source_with_cadastral(connection)

    result = asyncio.run(source.read_feature_by_reference("cadastral-parcels", "C773_002800.29", feature_id=42))

    assert result["id"] == 42
    # The PK predicate keeps the lookup off the unindexed reference columns,
    # while the reference predicate rejects a stale or mismatched id.
    assert "AND t.id = $3" in connection.sql
    assert connection.params == ("C773_002800.29", "C773_002800.29", 42)


@pytest.mark.asyncio
async def test_point_enrichment_falls_back_to_canonical_source():
    feature = {"type": "Feature", "properties": {"national_cadastral_reference": "C773_002800.29"}}
    source = MagicMock(available=True)
    source.read_feature_at_point = AsyncMock(return_value=feature)

    with patch.object(enrichment_module.stats_service, "cadastral_store_available", return_value=False), \
         patch.object(enrichment_module, "get_map_layer_source", return_value=source):
        result = await enrichment_module.get_parcel_at_point(42.07, 11.85)

    assert result == feature
    source.read_feature_at_point.assert_awaited_once_with("cadastral-parcels", 42.07, 11.85)


@pytest.mark.asyncio
async def test_point_enrichment_prefers_canonical_feature_id_over_local_copy():
    feature = {"type": "Feature", "id": 42, "properties": {"national_cadastral_reference": "C773_002800.29"}}
    source = MagicMock(available=True)
    source.read_feature_at_point = AsyncMock(return_value=feature)
    local_lookup = Mock(return_value={"type": "Feature", "properties": {"national_cadastral_reference": "C773_002800.29"}})

    with patch.object(enrichment_module.stats_service, "cadastral_store_available", return_value=True), \
         patch.object(enrichment_module.stats_service, "get_parcel_at_point", local_lookup), \
         patch.object(enrichment_module, "get_map_layer_source", return_value=source):
        result = await enrichment_module.get_parcel_at_point(42.07, 11.85)

    assert result == feature
    assert result["id"] == 42
    local_lookup.assert_not_called()
    source.read_feature_at_point.assert_awaited_once_with("cadastral-parcels", 42.07, 11.85)


@pytest.mark.asyncio
async def test_point_enrichment_uses_local_copy_when_canonical_query_fails():
    feature = {"type": "Feature", "properties": {"national_cadastral_reference": "C773_002800.29"}}
    source = MagicMock(available=True)
    source.read_feature_at_point = AsyncMock(side_effect=RuntimeError("database unavailable"))
    local_lookup = Mock(return_value=feature)
    local_lookup_thread = AsyncMock(return_value=feature)

    with patch.object(enrichment_module.stats_service, "cadastral_store_available", return_value=True), \
         patch.object(enrichment_module.stats_service, "get_parcel_at_point", local_lookup), \
         patch.object(enrichment_module.asyncio, "to_thread", local_lookup_thread), \
         patch.object(enrichment_module, "get_map_layer_source", return_value=source):
        result = await enrichment_module.get_parcel_at_point(42.07, 11.85)

    assert result == feature
    local_lookup_thread.assert_awaited_once_with(local_lookup, 42.07, 11.85)


@pytest.mark.asyncio
async def test_reference_enrichment_falls_back_to_canonical_source():
    feature = {"type": "Feature", "properties": {"national_cadastral_reference": "C773_002800.29"}}
    source = MagicMock(available=True)
    source.search_parcels_by_reference = AsyncMock(return_value=[{"id": 7}])
    source.read_feature_by_reference = AsyncMock(return_value=feature)

    with patch.object(enrichment_module.stats_service, "cadastral_store_available", return_value=False), \
         patch.object(enrichment_module, "get_map_layer_source", return_value=source):
        result = await enrichment_module.get_parcel_by_reference("C773_002800.29")

    assert result == feature
    source.read_feature_by_reference.assert_awaited_once_with(
        "cadastral-parcels", "C773_002800.29", feature_id=7
    )



@pytest.mark.asyncio
async def test_reference_enrichment_rejects_ambiguous_duplicate_polygons():
    source = MagicMock(available=True)
    source.search_parcels_by_reference = AsyncMock(return_value=[{"id": 7}, {"id": 8}])
    with patch.object(enrichment_module.stats_service, "cadastral_store_available", return_value=False), \
         patch.object(enrichment_module, "get_map_layer_source", return_value=source):
        with pytest.raises(enrichment_module.HTTPException) as error:
            await enrichment_module.get_parcel_by_reference("L781B016200.STRADA300")
    assert error.value.status_code == 409

def test_adjacent_lookup_returns_neighboring_features_excluding_self():
    connection = _Connection(rows=[{
        "id": 43,
        "canonical_reference": "C773_002800.30",
        "national_cadastral_reference": "C773_002800.30",
        "parcel": "30",
        "sheet": "28",
        "municipality_id": 7,
        "area_sqm": 88.0,
        "source_release": "2026-01",
        "geometry": '{"type":"Polygon","coordinates":[]}',
    }])
    source = _map_source_with_cadastral(connection)

    features = asyncio.run(source.read_adjacent_features("cadastral-parcels", "C773_002800.29"))

    assert len(features) == 1
    assert features[0]["properties"]["national_cadastral_reference"] == "C773_002800.30"
    assert "ST_Intersects" in connection.sql
    # Self-exclusion is by primary key: national_cadastral_reference is NULL
    # for whole regional loads, so excluding by reference kept the target.
    assert "t.id <> target.target_id" in connection.sql
    assert "IS DISTINCT FROM" not in connection.sql
    assert connection.params == ("C773_002800.29", "C773_002800.29", 25)


@pytest.mark.asyncio
async def test_adjacent_parcels_endpoint_returns_feature_collection():
    features = [{"type": "Feature", "properties": {"national_cadastral_reference": "C773_002800.30"}}]
    source = MagicMock(available=True)
    source.read_adjacent_features = AsyncMock(return_value=features)

    with patch.object(enrichment_module, "get_map_layer_source", return_value=source):
        result = await enrichment_module.get_adjacent_parcels(
            "C773_002800.29", limit=25, method="intersects", id=None
        )

    assert result == {"type": "FeatureCollection", "features": features}
    source.read_adjacent_features.assert_awaited_once_with(
        "cadastral-parcels", "C773_002800.29", limit=25, feature_id=None, method="intersects"
    )


def test_municipality_search_returns_compact_profiles_with_centroids():
    connection = _Connection(rows=[{
        "id": "1", "canonical_name": "Roma", "istat_code": "058091",
        "source_release": "2025", "latitude": 41.9, "longitude": 12.5,
    }])
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    result = asyncio.run(source.search_municipalities("Roma", 20))

    assert result[0]["canonical_name"] == "Roma"
    assert result[0]["latitude"] == 41.9
    assert "ILIKE" in connection.sql
    assert "ST_Y(ST_Centroid" in connection.sql
    # Substring name match first ($1), ISTAT prefix ($2), then the exact and
    # prefix ranking terms; binding the bare query to $1 made "Rom" find nothing.
    assert "t.name ILIKE $1" in connection.sql and "t.pro_com::text ILIKE $2" in connection.sql
    assert "FROM public.v_comuni_map AS t" in connection.sql
    assert connection.params == ("%Roma%", "Roma%", "Roma", "Roma%", 20)


def test_health_contract_checks_geometry_srid():
    connection = _Connection(row=("market-zones", True, 10, True, True, 4326))
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    result = asyncio.run(source.health())

    assert result[0]["available"] is True
    assert result[0]["row_estimate"] == 10
    assert "table" not in result[0]
    assert "geometry_columns" in connection.sql
    assert "'%USING gist%'" in connection.sql
    assert connection.params[-1] == MAP_LAYERS[-1].source_srid


def test_unconfigured_source_reports_every_layer_unavailable():
    source = PostgresMapLayerSource(None)
    source.connection_source = None

    result = asyncio.run(source.health())

    assert [item["id"] for item in result] == [layer.id for layer in MAP_LAYERS]
    assert not any(item["available"] for item in result)


def test_unknown_layer_is_rejected():
    try:
        get_map_layer("not-a-table")
    except KeyError:
        pass
    else:
        raise AssertionError("unknown layer was accepted")


def test_source_database_requires_an_explicit_source_dsn(monkeypatch):
    monkeypatch.setenv("STATS_POSTGRES_ENABLE", "1")
    monkeypatch.setenv("STATS_POSTGRES_DSN", "postgresql+asyncpg://user:pass@localhost/db")
    monkeypatch.delenv("AECS4U_SOURCE_ISTAT_DATABASE_URL", raising=False)
    monkeypatch.delenv("ISTAT_POSTGRES_DSN", raising=False)
    assert _AsyncpgConnectionSource.database_from_environment("istat") is None

    monkeypatch.setenv("AECS4U_SOURCE_ISTAT_DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/istat")
    source = _AsyncpgConnectionSource.database_from_environment("istat")
    assert source is not None
    assert source.dsn.startswith("postgresql://")


def test_api_and_frontend_expose_catalog_health_and_tiles():
    api = API_SOURCE.read_text(encoding="utf-8")
    frontend = FRONTEND_SOURCE.read_text(encoding="utf-8")
    assert '@api_router.get("/map/layers")' in api
    assert '@api_router.get("/map/layers/health")' in api
    assert '@api_router.get("/map/layers/{layer_id}/features/{feature_id}")' in api
    assert '@api_router.get("/tiles/map-layers/{layer_id}/{z}/{x}/{y}.pbf")' in api
    assert "/api/v1/map/layers/health" in frontend
    assert "L.vectorGrid.protobuf(spec.tile_url" in frontend
    assert "setCanonicalMapLayerOpacity" in frontend
    assert "canonical-layer-status" in frontend
    assert "canonicalLayerOpacities" in frontend
    assert "_canonicalLoadFeatureDetails" in frontend
    assert "_canonicalHttpUrl" in frontend
    assert "target=\"_blank\"" in frontend
    assert "document_url" in frontend
    assert "detail_url" in frontend


def test_consumer_map_has_geojson_fallback():
    consumer = (Path(__file__).parents[1] / "land_registry" / "consumer.py").read_text(encoding="utf-8")
    embedded = (Path(__file__).parents[1] / "land_registry" / "static" / "consumer-map.js").read_text(encoding="utf-8")
    assert '@consumer_router.get("/map/layers/{layer_id}/features")' in consumer
    assert '@consumer_router.get("/map/layers/{layer_id}/features/{feature_id}")' in consumer
    assert "/features" in embedded
    assert "refreshCanonicalGeoJson" in embedded


@pytest.mark.asyncio
async def test_poi_endpoint_accepts_comma_separated_categories():
    with patch.object(enrichment_module.stats_service, "aget_pois_near", AsyncMock(return_value={})) as pois:
        await enrichment_module.get_pois(38.09, 13.39, radius_km=2, categories=["schools,supermarkets", "parks"])

    pois.assert_awaited_once_with(38.09, 13.39, radius_km=2, categories=["schools", "supermarkets", "parks"])


def test_adjacent_lookup_resolves_target_by_primary_key_when_known():
    connection = _Connection(rows=[])
    source = _map_source_with_cadastral(connection)

    asyncio.run(source.read_adjacent_features("cadastral-parcels", "C773_002800.29", feature_id=42))

    assert "substr(md5('cadastral-parcels:'" in connection.sql
    assert "AND id = $3" in connection.sql
    assert connection.params == ("C773_002800.29", "C773_002800.29", 42, 25)


def test_boundary_layer_carries_its_own_names_without_a_unit_join():
    # The administrative views expose the name and level on each row; dropping
    # them made search results and boundary tiles show bare ISTAT codes.
    boundaries = PostgresMapLayerSource._source_columns(get_map_layer("geo-boundaries"))
    assert 't."canonical_name"' in boundaries
    assert 't."unit_type"' in boundaries
    assert "geo.geo_unit" not in boundaries and "u.canonical_name" not in boundaries


def test_municipality_search_selects_a_resolved_name():
    connection = _Connection(rows=[])
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    asyncio.run(source.search_municipalities("Roma", 5))

    assert "t.name AS canonical_name" in connection.sql


@pytest.mark.asyncio
async def test_map_search_runs_parcel_lookup_on_reserved_search_pool():
    # Keep parcel search on its reserved pool instead of queuing behind tiles.
    from fastapi import Response
    from land_registry.routers import api as api_module

    tile_source = MagicMock(available=True)
    tile_source.search_parcels_by_reference = AsyncMock(return_value=[])
    search_source = MagicMock(available=True)
    search_source.search_parcels_by_reference = AsyncMock(return_value=[{
        "id": 5226219, "canonical_reference": "L781B016200.14", "municipality_name": "Verona", "sheet": "162",
    }])
    with patch.object(api_module, "ensure_map_search_source_warm", AsyncMock()) as warm_search, \
         patch.object(api_module, "get_map_layer_source", return_value=tile_source), \
         patch.object(api_module, "get_map_search_source", return_value=search_source):
        result = await api_module.search_map(Response(), query="L781B016200.14", q=None, limit=10)

    warm_search.assert_awaited_once()
    search_source.search_parcels_by_reference.assert_awaited_once_with("L781B016200.14", 10)
    tile_source.search_parcels_by_reference.assert_not_awaited()
    assert result["results"][0]["label"] == "L781B016200.14"


@pytest.mark.asyncio
async def test_search_pool_is_warmed_ahead_of_first_query():
    from land_registry import map_layers

    connection_source = MagicMock()
    connection_source._get_pool = AsyncMock()
    cadastral_connection_source = MagicMock()
    cadastral_connection_source._get_pool = AsyncMock()
    search_source = MagicMock(
        connection_source=connection_source,
        cadastral_connection_source=cadastral_connection_source,
    )
    search_source._layer_source_for = AsyncMock()
    with patch.object(map_layers, "get_map_search_source", return_value=search_source):
        await map_layers.warm_map_search_source()

    connection_source._get_pool.assert_awaited_once()
    cadastral_connection_source._get_pool.assert_awaited_once()
    search_source._layer_source_for.assert_awaited_once_with(
        map_layers.get_map_layer("cadastral-parcels")
    )


def test_catalog_carries_presentation_fields_for_the_layers_card():
    from land_registry.map_layers import MAP_LAYERS, map_layer_catalog

    groups = {
        "administrative", "administrative-boundaries", "cadastral", "market",
        "risk", "demographics", "territory", "energy",
    }
    catalog = map_layer_catalog()
    assert {layer["group"] for layer in catalog} <= groups
    for layer in catalog:
        assert layer["color"].startswith("#") and len(layer["color"]) == 7
        assert 0 <= layer["fill_opacity"] <= 0.6
    drawn = [layer for layer in MAP_LAYERS if layer.id != "raster-coverage"]
    assert len({layer.z_order for layer in drawn}) == len(drawn)
    assert len({layer.color for layer in drawn}) == len(drawn)


def test_boundary_levels_are_separate_layers_with_an_increasing_zoom_ladder():
    from land_registry.map_layers import _ADMIN_BOUNDARY_UNIT_TYPES, get_map_layer

    # Each administrative level is its own layer (one prepared view each), so
    # the zoom ladder is the layers' min_zoom values, not a per-layer list.
    by_unit = {unit: get_map_layer(layer_id) for layer_id, unit in _ADMIN_BOUNDARY_UNIT_TYPES.items()}
    assert set(by_unit) == {"region", "province", "municipality", "geographic_area"}
    assert all(layer.group == "administrative-boundaries" for layer in by_unit.values())
    assert by_unit["region"].min_zoom < by_unit["province"].min_zoom < by_unit["municipality"].min_zoom
    assert get_map_layer("geo-boundaries").public()["unit_levels"] == []
    assert get_map_layer("maritime-concessions").kind == "mixed"


def test_census_sections_use_a_catalog_colour_ramp():
    ramp = get_map_layer("census-sections").public()["color_ramp"]
    assert ramp["property"] == "pop21" and "pop21" in get_map_layer("census-sections").properties
    values = [stop["value"] for stop in ramp["stops"]]
    assert values == sorted(values) and len(values) >= 2
    assert get_map_layer("geo-boundaries").public()["color_ramp"] is None


def test_seismic_and_solar_layers_are_data_driven():
    seismic = get_map_layer("seismic-classification")
    match = seismic.public()["color_match"]
    assert match["property"] == "zone_label" and match["property"] in seismic.properties
    assert [case["contains"] for case in match["cases"]] == ["1", "2", "3", "4"]
    solar = get_map_layer("solar-potential")
    ramp = solar.public()["color_ramp"]
    assert ramp["property"] == "high_viability_pct" and "high_viability_pct" in solar.properties
    values = [stop["value"] for stop in ramp["stops"]]
    assert values == sorted(values)
    assert get_map_layer("postal-zones").public()["color_match"] is None


def test_sales_color_by_controls_explain_why_they_are_inert():
    script = (Path(__file__).parents[1] / "land_registry" / "static" / "map-v2.js").read_text(encoding="utf-8")
    assert "function syncSalesGeoControls" in script and "salesGeoHint" in script
    for name in ("map_v2.html", "theme_overrides/map_v2.html"):
        assert 'id="salesGeoHint"' in (Path(__file__).parents[1] / "land_registry" / "templates" / name).read_text(encoding="utf-8")


def test_catalog_caps_tile_requests_so_high_zooms_overzoom_instead_of_fanning_out():
    from land_registry.map_layers import map_layer_catalog

    for layer in map_layer_catalog():
        assert 1 <= layer["tile_max_zoom"] <= 22, layer["id"]
        # A source must be requestable at its own minimum zoom.
        assert layer["tile_max_zoom"] >= layer["min_zoom"], layer["id"]


def test_map_pool_defaults_to_four_connections_and_honours_the_environment(monkeypatch):
    from land_registry.map_layers import _AsyncpgConnectionSource

    monkeypatch.delenv("MAP_DB_POOL_MAX", raising=False)
    assert _AsyncpgConnectionSource("postgresql://u@h/db").max_connections == 4
    monkeypatch.setenv("MAP_DB_POOL_MAX", "6")
    assert _AsyncpgConnectionSource("postgresql://u@h/db").max_connections == 6
    monkeypatch.setenv("MAP_DB_POOL_MAX", "not-a-number")
    assert _AsyncpgConnectionSource("postgresql://u@h/db").max_connections == 4
    monkeypatch.setenv("MAP_DB_POOL_MAX", "500")
    assert _AsyncpgConnectionSource("postgresql://u@h/db").max_connections == 32
    # An explicit size (the dedicated cadastral pools use 2) is never overridden.
    assert _AsyncpgConnectionSource("postgresql://u@h/db", max_connections=2).max_connections == 2


def test_geojson_flag_filter_runs_in_the_database_for_parcel_flags():
    """Auction parcels are selected by SQL, not by downloading every parcel page."""
    connection = _Connection(rows=[])
    source = _map_source_with_cadastral(connection)

    asyncio.run(source.read_geojson("cadastral-parcels", (11.0, 45.4, 11.01, 45.41), 100, flag="is_auction_sale"))

    assert 't."is_auction_sale" IS TRUE' in connection.sql
    assert connection.sql.index('IS TRUE') < connection.sql.index("ORDER BY")


def test_geojson_flag_filter_ignores_unknown_columns_and_layers_without_them():
    connection = _Connection(rows=[])
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    # Not an allow-listed flag: never interpolated into SQL.
    asyncio.run(source.read_geojson("cadastral-parcels", (11.0, 45.4, 11.01, 45.41), 100, flag="geom; DROP TABLE x"))
    assert "DROP" not in connection.sql and "IS TRUE" not in connection.sql
    # An allow-listed flag on a layer that has no such column is ignored too.
    asyncio.run(source.read_geojson("census-sections", (12, 41, 13, 42), 100, flag="is_auction_sale"))
    assert "IS TRUE" not in connection.sql


class _ProtectionConnection(_Connection):
    """Answers the readiness probes: relation, columns and per-type row existence."""

    def __init__(self, types_with_rows, *, reviewed_heritage=False):
        super().__init__()
        self.types_with_rows = set(types_with_rows)
        self.reviewed_heritage = reviewed_heritage

    async def fetch(self, sql, *params):
        return [
            {"name": name}
            for name in (
                "id", "protection_type", "category", "source", "source_id", "source_label",
                "act_reference", "source_url", "is_binding", "source_release", "geom",
                "licence_reviewed", "geometry_type", "geometry_precision", "spatial_relation",
                "distance_m", "distance_method",
            )
        ]

    async def fetchval(self, sql, *params):
        if "to_regclass" in sql:
            return "spatial.protection_area"
        if "licence_reviewed IS TRUE" in sql:
            return self.reviewed_heritage
        return params[0] in self.types_with_rows


@pytest.mark.parametrize(
    ("loaded", "reviewed_heritage", "expected"),
    [
        ({"landscape"}, False, {"landscape-constraints"}),
        ({"landscape", "cultural_heritage"}, False, {"landscape-constraints"}),
        ({"landscape", "cultural_heritage"}, True, {"landscape-constraints", "heritage-protections"}),
        (set(), False, set()),
    ],
)
def test_protection_layers_are_offered_only_when_reviewed_heritage_exists(loaded, reviewed_heritage, expected):
    connection = _ProtectionConnection(loaded, reviewed_heritage=reviewed_heritage)
    source = PostgresMapLayerSource(connection_source=_ConnectionSource(connection))
    assert asyncio.run(source.available_protection_layer_ids()) == expected


def test_census_sections_do_not_require_a_local_gist_index():
    # The relation is a foreign table; its GiST index lives in the census database.
    assert get_map_layer("census-sections").require_gist_index is False


@pytest.mark.parametrize(
    ("label", "colour"),
    [
        ("1", "#7d1515"), ("1a", "#7d1515"), ("1-2A", "#7d1515"),
        ("2", "#c44444"), ("2B", "#c44444"), ("2A-3A-3B", "#c44444"), ("2B-3A", "#c44444"),
        ("3", "#e6a700"), ("3S", "#e6a700"),
        ("4", "#5b8f55"),
    ],
)
def test_seismic_zone_labels_resolve_to_the_zone_colours(label, colour):
    # Mirrors the map's case expression: the first case whose text occurs in the
    # lower-cased label wins. The source labels are bare codes, never "zone 1".
    cases = get_map_layer("seismic-classification").public()["color_match"]["cases"]
    fallback = get_map_layer("seismic-classification").color
    resolved = next((case["color"] for case in cases if case["contains"].lower() in label.lower()), fallback)
    assert resolved == colour


def test_egms_tiles_never_exceed_the_feature_cap_at_the_minimum_zoom():
    # EGMS cells are 100 m squares. The tile query has an unordered LIMIT, so any tile
    # that could hold more cells than the cap would be silently truncated.
    layer = get_map_layer("surface-subsidence")
    tile_width_m = 40075016.686 / 2 ** layer.min_zoom  # widest case: the equator
    assert (tile_width_m / 100) ** 2 <= layer.max_features


def _tile_sql(layer_id, z, x, y):
    connection = _Connection()
    source = PostgresMapLayerSource(_ConnectionSource(connection))
    assert asyncio.run(source.read_mvt(layer_id, z, x, y)) == b"mvt"
    return connection


def test_size_ranked_layers_drop_subpixel_features_then_keep_the_largest():
    layer = get_map_layer("landslide-hazard")
    connection = _tile_sql("landslide-hazard", 8, 136, 95)
    sql = connection.sql
    # Ranking runs in a subquery on the size column, before geometry is processed.
    assert 'ORDER BY t."area_sqm" DESC NULLS LAST' in sql
    assert 't."area_sqm" IS NULL OR t."area_sqm" >=' in sql
    assert connection.params[0] == layer.max_features + 1
    ranking = sql[sql.index("FROM (\n") : sql.index(") AS t CROSS JOIN bounds")]
    assert "ORDER BY" in ranking and "LIMIT" in ranking
    assert "ST_AsMVTGeom" not in ranking and "ST_ClipByBox2D" not in ranking


def test_truncated_tiles_carry_a_marker_layer_and_exact_cap():
    for layer_id, z, x, y in (("landslide-hazard", 8, 136, 95), ("market-zones", 12, 2100, 1500)):
        cap = get_map_layer(layer_id).max_features
        sql = _tile_sql(layer_id, z, x, y).sql
        assert "'_truncated'" in sql and f"> {cap}" in sql and f"LIMIT {cap}" in sql


def test_pixel_threshold_shrinks_with_zoom_and_latitude():
    from land_registry.map_layers import _one_pixel_area_m2

    # One 512px-tile pixel at the equator is about 306 m at z8.
    assert _one_pixel_area_m2(8, 128) ** 0.5 == pytest.approx(40075016.686 / 256 / 512, rel=0.01)
    assert _one_pixel_area_m2(9, 256) < _one_pixel_area_m2(8, 128)
    # Further north a Mercator pixel covers less ground, so the threshold is smaller.
    assert _one_pixel_area_m2(8, 95) < _one_pixel_area_m2(8, 128)


def test_maritime_concessions_cluster_below_the_cluster_zoom_only():
    layer = get_map_layer("maritime-concessions")
    assert layer.cluster_below_zoom == 12
    clustered = _tile_sql("maritime-concessions", 7, 67, 46).sql
    assert "ST_SnapToGrid" in clustered and "point_count" in clustered
    assert "_truncated" not in clustered and "polygon_keys" not in clustered
    detailed = _tile_sql("maritime-concessions", 12, 2190, 1520).sql
    assert "polygon_keys" in detailed and "ST_SnapToGrid" not in detailed


def test_dense_layers_have_caps_that_fit_their_measured_worst_tiles():
    # Measured over 15 cities: the most source rows matching one tile's filter.
    assert get_map_layer("cadastral-parcels").max_features >= 9290  # Venice z14
    assert get_map_layer("cadastral-sheets").max_features >= 2043  # Milan z10
    census = get_map_layer("census-sections")
    assert census.min_zoom >= 13 and census.max_features >= 1875  # Rome z13
    assert get_map_layer("cadastral-parcels").size_column == "area_sqm"


def test_feature_details_use_the_v2_geometry_source_id():
    connection = _Connection(row={"source_feature_id": 26937, "zone_code": "B1"})
    source = PostgresMapLayerSource(_ConnectionSource(connection))

    result = asyncio.run(source.read_feature_details("market-zones", 26937))

    assert result["id"] == 26937
    assert 't."source_feature_id" = $1' in connection.sql
    assert connection.params == (26937,)


def test_market_zones_read_the_omi_v2_geometry_export_directly():
    # The stable export owns geometry and its public display fields.
    from land_registry.map_layers import _DIRECT_LAYER_SOURCES

    layer = get_map_layer("market-zones")
    assert layer.table == "omi_v2_ref.v_zone_geometry"
    assert layer.id_column == "source_feature_id"
    assert not hasattr(layer, "fallback_tables")
    assert _DIRECT_LAYER_SOURCES["market-zones"] == ("omi", "omi_v2_ref.v_zone_geometry")


def test_anbsc_layer_reads_the_export_schema_of_the_anbsc_database():
    from land_registry.map_layers import _DIRECT_LAYER_SOURCES, _AsyncpgConnectionSource

    layer = get_map_layer("anbsc-confiscated-assets")
    # Only the stable export schema is read, never the internal anbsc_v2 tables.
    assert layer.table == "anbsc_v2_ref.v_municipality_map"
    assert _DIRECT_LAYER_SOURCES["anbsc-confiscated-assets"] == ("anbsc", layer.table)
    # One point per ISTAT municipality: the integer ISTAT code is the feature id.
    assert layer.kind == "point" and layer.id_column == "istat_code"
    assert layer.id_column in layer.properties
    # PostGIS lives in its own schema in the anbsc database (it has no public schema).
    assert _AsyncpgConnectionSource.POSTGIS_SEARCH_PATHS["anbsc"] == "anbsc_v2_ref,postgis"
    # Optional source: a deployment without the ANBSC database must not fail preflight.
    assert layer.preflight_required is False and layer.sparse is True
    public = layer.public()
    assert public["default_color_mode"] == "asset-count"
    assert [mode["id"] for mode in public["color_modes"]] == ["asset-count", "estimated-value"]
    assert {mode["property"] for mode in public["color_modes"]} <= set(layer.properties)
    assert "ANBSC" in public["source"]


def test_egms_layer_offers_selectable_colour_modes():
    layer = get_map_layer("surface-subsidence")
    public = layer.public()
    modes = {mode["id"]: mode for mode in public["color_modes"]}
    assert public["default_color_mode"] == "risk-class"
    assert list(modes) == [
        "risk-class", "risk-index", "mean-velocity", "velocity-class", "acceleration", "trend", "signal-quality",
    ]
    # Every plotted property has to be in the tile, or the fill would silently fall back to no-data.
    assert {mode["property"] for mode in modes.values()} <= set(layer.properties)
    # The five source classes, in order of severity, each with its own colour.
    for mode_id in ("risk-class", "velocity-class"):
        cases = modes[mode_id]["cases"]
        assert [case["value"] for case in cases] == ["1", "2", "3", "4", "5"]
        assert len({case["color"] for case in cases}) == 5
    # Signed quantities need a neutral midpoint so lowering and uplift read as opposites.
    for mode_id in ("mean-velocity", "acceleration"):
        values = [stop["value"] for stop in modes[mode_id]["stops"]]
        assert values == sorted(values) and values[0] < 0 < values[-1] and 0 in values
        assert modes[mode_id]["unit"]
    assert {case["value"] for case in modes["trend"]["cases"]} == {"accelerazione", "stabile", "decelerazione"}
    assert {case["value"] for case in modes["signal-quality"]["cases"]} == {"buona", "moderata", "scarsa"}
    # Tile contents changed, so browsers must refetch.
    assert layer.tile_revision == "4" and public["tile_url"].endswith("?v=4")


def test_layers_without_colour_modes_keep_their_flat_or_legacy_styling():
    for layer in MAP_LAYERS:
        if layer.id in {"surface-subsidence", "mef-irpef-income", "anbsc-confiscated-assets"}:
            continue  # the layers that declare colour modes
        public = layer.public()
        assert public["color_modes"] == [] and public["default_color_mode"] == ""


def test_colour_mode_definitions_are_validated_at_import_time():
    from land_registry.map_layers import MapLayerColorMode, MapLayerSpec

    ramp = MapLayerColorMode("m", "M", "value", "ramp", stops=((0, "#000"), (1, "#fff")))
    base = {"id": "demo", "title": "Demo", "table": "demo.t", "geometry_column": "geom", "properties": ("value",)}
    assert MapLayerSpec(**base, color_modes=(ramp,)).public()["default_color_mode"] == "m"
    with pytest.raises(ValueError, match="not in the tile"):
        MapLayerSpec(**{**base, "properties": ("other",)}, color_modes=(ramp,))
    with pytest.raises(ValueError, match="default colour mode"):
        MapLayerSpec(**base, color_modes=(ramp,), default_color_mode="missing")
    with pytest.raises(ValueError, match="duplicate"):
        MapLayerSpec(**base, color_modes=(ramp, ramp))
    with pytest.raises(ValueError, match="ascending"):
        MapLayerColorMode("bad", "Bad", "value", "ramp", stops=((1, "#000"), (0, "#fff")))
    with pytest.raises(ValueError, match="unique class values"):
        MapLayerColorMode("bad", "Bad", "value", "classes", cases=(("a", "#000", "A"), ("a", "#fff", "B")))
    with pytest.raises(ValueError, match="unknown kind"):
        MapLayerColorMode("bad", "Bad", "value", "gradient")


def test_colour_mode_text_is_translated_into_italian():
    import re

    from land_registry.map_layers import color_mode_strings

    po = (Path(__file__).parents[1] / "land_registry" / "translations" / "it" / "LC_MESSAGES" / "land_registry.po").read_text(encoding="utf-8")
    translated = set(re.findall(r'^msgid "(.+)"$', po, flags=re.MULTILINE))
    assert not [text for text in color_mode_strings() if text not in translated]
    assert {"Plot", "Legend", "Zoom in to level {n} to see this layer."} <= translated


def test_map_script_draws_the_chosen_colour_mode_and_keeps_it_in_the_link():
    script = (Path(__file__).parents[1] / "land_registry" / "static" / "map-v2.js").read_text(encoding="utf-8")
    for name in ("function colorModeExpression", "function applyColorMode", "function updateColorLegends", "function writeColorModesUrl"):
        assert name in script
    # Repainting reuses the loaded tiles instead of re-adding the layer.
    assert "setPaintProperty(`fill-${layer.id}`, 'fill-color'" in script


def test_anncsu_layer_reads_the_export_schema_of_the_anncsu_database():
    from land_registry.map_layers import _DIRECT_LAYER_SOURCES, _AsyncpgConnectionSource

    layer = get_map_layer("anncsu-addresses")
    # Only the stable export view is read: never the internal anncsu_v2 tables, the
    # deprecated legacy schemas, or per-region tables.
    assert layer.table == "anncsu_v2_ref.v_address_map"
    assert _DIRECT_LAYER_SOURCES["anncsu-addresses"] == ("anncsu", layer.table)
    assert layer.id_column == "access_id" and layer.id_column in layer.properties
    assert layer.source_srid == 4258 and layer.kind == "point"
    # PostGIS has its own schema in that database.
    assert _AsyncpgConnectionSource.POSTGIS_SEARCH_PATHS["anncsu"] == "anncsu_v2_ref,postgis"
    # A view has no GiST index of its own; the optional layer must not block preflight.
    assert layer.require_gist_index is False and layer.preflight_required is False
    # The dedicated ANNCSU connection and the region-table union are gone.
    source = PostgresMapLayerSource(connection_source=object())
    assert not hasattr(source, "anncsu_connection_source")
    assert not hasattr(PostgresMapLayerSource, "_anncsu_union_relation")
    assert not hasattr(_AsyncpgConnectionSource, "_ANNCSU_SEARCH_PATH")
    # Dense low-zoom tiles cluster points; the grid snap must use the 5-argument form so
    # it works where PostGIS's schema was renamed.
    assert "ST_SnapToGrid(c.pt, 0, 0," in (Path(__file__).parents[1] / "land_registry" / "map_layers.py").read_text(encoding="utf-8")
