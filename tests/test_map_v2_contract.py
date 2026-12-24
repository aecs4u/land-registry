"""Contracts for the direct cadastral map migration target."""

import re
from pathlib import Path

from land_registry.map_observability import MapMetrics, map_route_bucket
from land_registry.map_layers import MAP_LAYERS

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "land_registry/templates/map_v2.html").read_text(encoding="utf-8")
THEME_TEMPLATE = (ROOT / "land_registry/templates/theme_overrides/map_v2.html").read_text(encoding="utf-8")
BASE_TEMPLATE = (ROOT / "land_registry/templates/base.html").read_text(encoding="utf-8")
# The parcel side sheet lives in two modules loaded before map-v2.js; the
# contracts below describe the page's browser code as a whole.
PANEL_CORE = (ROOT / "land_registry/static/parcel-panel-core.js").read_text(encoding="utf-8")
PANEL_VIEW = (ROOT / "land_registry/static/parcel-panel.js").read_text(encoding="utf-8")
MAP_SCRIPT = (ROOT / "land_registry/static/map-v2.js").read_text(encoding="utf-8")
SCRIPT = "\n".join((MAP_SCRIPT, PANEL_CORE, PANEL_VIEW))
STYLES = (ROOT / "land_registry/static/map-v2.css").read_text(encoding="utf-8")
API = (ROOT / "land_registry/routers/api.py").read_text(encoding="utf-8")
MAIN = (ROOT / "land_registry/main.py").read_text(encoding="utf-8")
OBSERVABILITY = (ROOT / "land_registry/map_observability.py").read_text(encoding="utf-8")


def test_direct_map_has_one_authoritative_map_and_table_action():
    assert 'id="directMap"' in TEMPLATE
    assert "new maplibregl.Map" in SCRIPT
    assert 'href="/map?panel=table"' in TEMPLATE
    assert 'id="legacyAnalysisLink"' in TEMPLATE
    assert "`/map?panel=table&parcel=" in SCRIPT
    assert 'async def serve_map_shell' in MAIN
    assert 'return await serve_direct_map(request' in MAIN
    assert '"/map-legacy",' in MAIN


def test_direct_map_resolves_tiles_and_skips_signed_out_user_calls():
    # Root-relative tile URLs never resolve inside MapLibre's blob: workers.
    assert "absoluteTileUrl(layer.tile_url)" in SCRIPT
    # Same CARTO API-key gate as the legacy map; keyless CARTO is watermarked.
    assert "window.cartoApiKey" in TEMPLATE and "window.cartoApiKey" in SCRIPT
    assert "World_Light_Gray_Base" in SCRIPT
    # Signed-out visitors must not request per-user endpoints (401 noise).
    assert '"signed_in": user is not None' in MAIN
    assert "window.landRegistrySignedIn" in TEMPLATE and "window.landRegistrySignedIn" in SCRIPT
    # Parcel labels need glyphs; they are self-hosted, not fetched from a font CDN.
    assert "/static/fonts/{fontstack}/{range}.pbf" in SCRIPT
    assert "'text-font': ['noto-sans-regular']" in SCRIPT
    assert (ROOT / "land_registry/static/fonts/noto-sans-regular/0-255.pbf").is_file()
    assert (ROOT / "land_registry/static/fonts/OFL.txt").is_file()


def test_parcel_number_labels_start_at_zoom_sixteen():
    label_function = re.search(r"function addParcelLabels\(\)\s*\{(.*?)\n  \}", MAP_SCRIPT, re.S)
    assert label_function
    assert re.search(r"\bminzoom:\s*16\b", label_function.group(1))


def test_direct_map_uses_catalog_vector_tiles_and_raster_fallback():
    assert "fetch('/api/v1/map/layers')" in SCRIPT
    assert "layer.tile_url" in SCRIPT
    assert "/api/v1/tiles/cadastral-boundaries/{z}/{x}/{y}.png?layer=ple" in SCRIPT
    assert "handleLayerFailure" in SCRIPT
    assert "FullscreenControl" in SCRIPT
    assert "map-layer-swatch" in SCRIPT


def test_direct_map_has_a_no_preload_cadastral_parcel_finder():
    for template in (TEMPLATE, THEME_TEMPLATE):
        for element_id in (
            "mapParcelFinder", "parcelFinderRegion", "parcelFinderProvince",
            "parcelFinderMunicipality", "parcelFinderSheet", "parcelFinderParcel",
            "parcelFinderSubmit", "parcelFinderStatus",
        ):
            assert f'id="{element_id}"' in template
    for path in (
        "/api/v1/map/cadastral/regions",
        "/api/v1/map/cadastral/provinces?region=",
        "/api/v1/map/cadastral/municipalities?",
        "/api/v1/map/cadastral/sheets?",
        "/api/v1/map/cadastral/parcels?",
    ):
        assert path in SCRIPT
    # The finder reads the cadastral map database, not the legacy file tree or the stats store.
    finder = MAP_SCRIPT[MAP_SCRIPT.index("function loadParcelFinderRegions()"):MAP_SCRIPT.index("function setupParcelFinder()")]
    assert "/api/v1/get-regions/" not in finder and "/api/v1/enrichment/fogli/" not in finder
    for route in ("regions", "provinces", "municipalities", "sheets", "parcels"):
        assert f'@api_router.get("/map/cadastral/{route}")' in API
    assert "setupParcelFinder()" in SCRIPT


def test_direct_map_supports_selection_search_url_state_and_enrichment():
    for value in (
        "/api/v1/map/search?query=",
        "/api/v1/enrichment/parcel/at-point?",
        "/api/v1/enrichment/parcel/by-reference/",
        "/api/v1/enrichment/parcel/details/",
        "history.replaceState",
        "selected-parcel",
        "copyLink",
        "clearParcelSelection",
        "parcel-enrichment",
        "mousemove",
        "parcelReportLink",
        "/api/v1/enrichment/parcel/dossier/",
        "searchController.abort()",
        "controller.signal",
        "Geometry",
        "parcelSaveButton",
        "/api/v1/saved-parcels",
        "Sign in to save parcels",
        "activeLayers",
        "initializingLayers",
        "Approximate data extent",
        "Coverage not reported",
        "role === 'admin-substitute'",
        "enableAdministrativeSubstitute",
        "releaseAdministrativeSubstitute",
        "updateParcelZoomAffordance",
        "Zoom in to select a parcel",
        "blockMetadataHtml",
        "Concession documents",
        "detail_url.replace",
        "canonicalHttpUrl",
        "target=\"_blank\"",
        "document_url",
        "dataset_version",
        "model_version",
        "spatial_resolution",
        "parcel-block-chips",
        "benchmarks",
        "parcel-block-benchmarks",
        "loadShortlist",
        "status_vocabulary",
        "shortlistSummary",
        "shortlistStatusFilter",
        "shortlistPriorityFilter",
        "shortlistHazardFilter",
        "active_hazard=true",
        "data-shortlist-open",
        "shortlistReference(item)",
        "REF=([^|]+)",
    ):
        assert value in SCRIPT

    assert 'id="parcelShortlistCard"' in TEMPLATE
    assert 'id="shortlistStatusFilter"' in TEMPLATE
    assert 'id="shortlistHazardFilter"' in TEMPLATE
    assert "parcel-shortlist-card" in STYLES


def test_direct_map_shortlist_opens_legacy_source_keys_by_reference():
    helper = re.search(
        r"function shortlistReference\(item\) \{(?P<body>.*?)\n  \}",
        SCRIPT,
        re.DOTALL,
    )
    assert helper is not None
    body = helper.group("body")

    national_reference = body.index("item.national_reference")
    source_key = body.index("String(item.source_key || '')")
    ref_match = body.index("sourceKey.match(/(?:^|\\|)REF=([^|]+)/)")
    decode = body.index("decodeURIComponent(match[1])")
    identity_fallback = body.index("item.parcel_identity_id || ''")

    assert national_reference < source_key < ref_match < decode < identity_fallback


def test_direct_map_shows_admin_substitute_below_parcel_zoom():
    assert "ADMIN_SUBSTITUTE_LAYER_IDS" in SCRIPT
    assert "geo-boundaries" in SCRIPT
    assert "layer?.role === 'admin-substitute'" in SCRIPT
    assert any(layer.id == "geo-boundaries" and layer.role == "admin-substitute" for layer in MAP_LAYERS)
    assert "parcelMinZoom()" in SCRIPT
    assert "state.map.getZoom() < parcelMinZoom()" in SCRIPT
    assert "state.adminSubstituteAutoLayers.add(layer.id)" in SCRIPT
    assert "state.adminSubstituteAutoLayers.forEach" in SCRIPT
    assert "syncLayerCheckbox(layer.id, true)" in SCRIPT
    assert "syncLayerCheckbox(layerId, false)" in SCRIPT
    # moveend also fires after zooms; the coverage note depends on bounds too.
    assert "state.map.on('moveend', updateParcelZoomAffordance)" in SCRIPT
    assert "parcel-block-chips" in STYLES
    assert "parcel-block-benchmarks" in STYLES


def test_direct_map_is_responsive_and_accessible():
    assert "@media (max-width: 700px)" in STYLES
    assert "focus-visible" in STYLES
    assert 'role="search"' in TEMPLATE
    assert 'aria-live="polite"' in TEMPLATE
    assert 'role="listbox"' in TEMPLATE
    assert 'aria-pressed="false"' in TEMPLATE
    assert "setAttribute('aria-pressed'" in SCRIPT


def test_direct_map_keeps_all_required_drawing_geometry_tools():
    for template in (TEMPLATE, THEME_TEMPLATE):
        for shape in ("polygon", "line", "rectangle", "circle", "point"):
            assert f'data-map-draw="{shape}"' in template
        for control in (
            'id="mapEditDrawingButton"', 'id="mapDeleteDrawingButton"',
            'id="mapImportDrawingsButton"', 'id="mapExportDrawingsButton"',
            'id="mapSaveDrawingsButton"', 'id="mapLoadDrawingsButton"',
        ):
            assert control in template

    for helper in (
        "workbenchCircleRadiusMeters", "workbenchCircleRing", "workbenchRectangleRing",
        "addWorkbenchDrawing", "drawingCollection()", "saveWorkbenchDrawings()",
        "loadWorkbenchDrawings()", "importWorkbenchDrawings(file)",
    ):
        assert helper in SCRIPT
    assert "drawing_shape: 'circle'" in SCRIPT
    assert "drawing_shape: 'rectangle'" in SCRIPT


def test_theme_map_owns_the_viewport_and_primary_accessibility_contract():
    assert 'id="main-content"' not in THEME_TEMPLATE
    assert 'id="directMapShell"' in THEME_TEMPLATE
    assert 'id="directMapHeading"' in THEME_TEMPLATE
    assert 'id="mapSearchForm"' in THEME_TEMPLATE
    assert 'id="directMap" class="direct-map" role="region"' in THEME_TEMPLATE
    assert "display: flex; flex-direction: column" in STYLES
    assert "flex: 1 1 auto" in STYLES
    assert "ResizeObserver" in SCRIPT
    assert "mapHasUsableSize" in SCRIPT
    assert "geolocation=(self)" in MAIN
    assert '"login_redirect_url": "/map"' in MAIN


def test_direct_map_closes_enrichment_overlay_and_adjacency_gaps():
    # Legacy's Explore panel toggle buttons (enrichment-layers.js), ported to
    # MapLibre GeoJSON sources on the direct map instead of Leaflet layer
    # groups — same generic /api/v1/enrichment/* endpoints.
    for value in (
        "toggleEnrichmentPois",
        "toggleEnrichmentFires",
        "toggleEnrichmentBulletin",
        "/api/v1/enrichment/pois/",
        "/api/v1/enrichment/fires",
        "/api/v1/enrichment/bulletin",
        "enrichment-poi",
        "enrichment-fires",
        "enrichment-bulletin",
        "window.topojson",
        # Single-parcel analogue of the legacy multi-select "Find Adjacent".
        "parcelAdjacentButton",
        "findAdjacentParcels",
        "/api/v1/enrichment/parcel/adjacent/",
        "adjacent-parcels",
        # Full raw-property dump, the single-parcel analogue of the legacy
        # attribute table (table-manager.js).
        "parcel-all-attributes",
    ):
        assert value in SCRIPT

    for template in (TEMPLATE, THEME_TEMPLATE):
        assert 'id="toggleEnrichmentPois"' in template
        assert 'id="toggleEnrichmentFires"' in template
        assert 'id="toggleEnrichmentBulletin"' in template
        assert 'id="parcelAdjacentButton"' in template
        assert 'id="parcelAdjacentResults"' in template
    assert "topojson-client" in BASE_TEMPLATE

    assert "enrichment-legend" in STYLES
    assert "parcel-all-attributes" in STYLES


def test_direct_map_closes_market_filter_and_attribute_table_gaps():
    # The direct-map auction toggle reads the enriched PVP map feed, clusters
    # its points, and applies the type, price, and upcoming filters locally.
    for value in (
        "toggleAuctionLayer",
        "/api/v1/sales/map-points?",
        "period: 'all'",
        "viewportBbox()",
        "bbox.join(',')",
        "auction-properties",
        "auction-clusters",
        "applyAuctionFilter",
        "/api/v1/sales/pvp/",
        "pvp_record",
        "auctionTypeFilter",
        "auctionMaxPrice",
        "auctionActiveOnly",
        # Legacy Table View (table-manager.js), scoped to one catalog layer's
        # current viewport instead of the whole uploaded GeoDataFrame.
        "tableView",
        "setTableViewOpen",
        "loadTableData",
        "/api/v1/map/layers/${encodeURIComponent(tableView.layerId)}/features",
        "mapTableLayerSelect",
        "mapTableFilter",
        "focusTableFeature",
    ):
        assert value in SCRIPT

    for template in (TEMPLATE, THEME_TEMPLATE):
        assert 'id="toggleAuctionLayer"' in template
        assert 'id="auctionTypeFilter"' in template
        assert 'id="auctionMaxPrice"' in template
        assert 'id="tableToggle"' in template
        assert 'id="mapTableCard"' in template
        assert 'id="mapTableLayerSelect"' in template

    assert "map-table-card" in STYLES
    assert "map-attribute-table" in STYLES


def test_adjacent_parcels_endpoint_is_registered():
    ENRICHMENT_SOURCE = (ROOT / "land_registry/routers/enrichment.py").read_text(encoding="utf-8")
    assert '@enrichment_router.get("/parcel/adjacent/{national_reference}")' in ENRICHMENT_SOURCE
    assert "read_adjacent_features" in ENRICHMENT_SOURCE


def test_map_search_is_allowlisted_and_bounded():
    assert '@api_router.get("/map/search")' in API
    assert "max_length=120" in API
    assert "source.search_municipalities" in API
    assert "get_parcel_by_reference" in API
    assert "component_match" in API
    assert "stats_service.get_parcels" in API
    assert '"feature": parcel' not in API
    assert "municipality_name" in SCRIPT


def test_map_exposes_privacy_preserving_operational_diagnostics():
    assert '@api_router.get("/map/metrics")' in API
    assert "MapMetricsMiddleware" in MAIN
    assert "latency_buckets_ms" in OBSERVABILITY
    assert "map_route_bucket" in OBSERVABILITY
    assert "query_string" not in OBSERVABILITY


def test_map_metrics_normalize_routes_and_bound_latency_state():
    metrics = MapMetrics()
    metrics.record("search", 200, 90)
    metrics.record("search", 503, 12001)
    snapshot = metrics.snapshot()

    assert map_route_bucket("/api/v1/map/search") == "search"
    assert map_route_bucket("/api/v1/tiles/map-layers/cadastral-parcels/16/1/2.pbf") == "canonical_vector_tile"
    assert map_route_bucket("/api/v1/map/search?query=secret") is None
    assert snapshot["requests"] == 2
    assert snapshot["errors"] == 1
    assert snapshot["routes"]["search"]["latency_buckets_ms"]["100"] == 1
    assert snapshot["routes"]["search"]["latency_buckets_ms"]["inf"] == 1


def test_direct_map_sales_and_poi_explorer_contract():
    for value in (
        "salesMapPointsUrl", "/api/v1/sales/map-points", "toggleSalesLayer",
        "sales-clusters", "sales-unclustered", "saleability_score",
        "appraisal_value", "dse_score", "salesPopupHtml", "salesGeoLayerType",
        "salesGeoMetric", "poiRadius", "poiCategories",
        "/api/v1/enrichment/poi-map", "/api/v1/enrichment/poi-report",
        "poiExportJson", "poiExportPdf", "googleMapsButton", "streetViewButton",
    ):
        assert value in SCRIPT or value in TEMPLATE
    for template in (TEMPLATE, THEME_TEMPLATE):
        assert 'id="toggleSalesLayer"' in template
        assert 'id="salesGeoLayerType"' in template
        assert 'id="poiCategories"' in template
        assert 'id="poiExportPdf"' in template


def test_map_audit_fixes_include_coverage_state_accessibility_and_table_paging():
    assert "coverage_bounds" in SCRIPT and "Outside the estimated data extent; coverage may vary." in SCRIPT
    assert "parcel_id" in SCRIPT and "searchActiveIndex" in SCRIPT
    assert "aria-activedescendant" in SCRIPT
    assert "offset: String((tableView.page - 1) * tableView.pageSize)" in SCRIPT
    assert "map-mobile-action-bar" in TEMPLATE
    assert "map-mobile-action-bar" in STYLES
    assert "retryTile" not in SCRIPT  # retries are bounded through the source tile set
    assert "Retry-After" in API and "MAP_PUBLIC_METRICS" in API
    assert "unpkg.com/leaflet@1.9.4/dist/leaflet.js" not in TEMPLATE


def test_theme_map_loads_topojson_parser_for_civil_protection_bulletin():
    # The bulletin is published as TopoJSON; without the parser the overlay
    # drew nothing and reported "(0)" alerts.
    assert "topojson-client" in THEME_TEMPLATE
    assert THEME_TEMPLATE.index("topojson-client") < THEME_TEMPLATE.index("asset_url('map-v2.js')")


def test_idle_handler_only_reacts_after_a_tile_loading_phase():
    # Unconditional idle work re-rendered the map forever and replaced every
    # status message with "Map ready".
    assert "state.map.on('idle', finishInitialTileLoad);" in SCRIPT
    idle = SCRIPT[SCRIPT.index("const finishInitialTileLoad = () => {"):]
    idle = idle[:idle.index("const finishInitialMapLoad")]
    assert "if (!state.tilesLoading) return;" in idle
    assert "state.mapReadyAnnounced" in idle
    assert "getLayoutProperty(id, 'visibility')" in SCRIPT


def test_attribute_table_keeps_pagination_visible_above_shortlist_chip():
    assert ".map-table-card { z-index: 4;" in STYLES
    assert ".map-table-card:not([hidden]) { display: flex; flex-direction: column; overflow: hidden; }" in STYLES


def _element_ids(template: str) -> list[str]:
    import re

    return re.findall(r'\bid="([^"]+)"', template)


def test_standalone_and_theme_templates_define_the_same_map_controls():
    # The theme override is what /map renders when aecs4u-theme is installed;
    # map_v2.html is the fallback. The theme supplies its own shell; the
    # fallback declares a local theme toggle, and both pages keep the map
    # controls and scripts in sync.
    shell_only = {"themeToggle", "sidebar-group-land-registry", "sidebar-group-account"}
    # Both templates render the shortlist toggle, but each uses its own id for
    # its chrome (the script binds ``.shortlist-toggle``, not the id).
    toggle_ids = {"shortlistToggleFallback", "shortlistToggleTheme"}
    assert set(_element_ids(TEMPLATE)) ^ set(_element_ids(THEME_TEMPLATE)) == shell_only | toggle_ids
    assert 'class="shortlist-toggle' in TEMPLATE and 'class="shortlist-toggle' in THEME_TEMPLATE


def test_map_templates_have_no_duplicate_element_ids():
    for template in (TEMPLATE, THEME_TEMPLATE):
        ids = _element_ids(template)
        assert len(ids) == len(set(ids)), sorted({i for i in ids if ids.count(i) > 1})


def test_map_templates_load_pinned_assets_with_integrity_and_topojson_before_script():
    for template in (TEMPLATE, THEME_TEMPLATE):
        assert "topojson-client@3.1.0" in template
        assert template.index("topojson-client") < template.index("asset_url('map-v2.js')")
        for needle in ("maplibre-gl.js", "maplibre-gl.css", "topojson-client.min.js"):
            tag = template[template.rindex("<", 0, template.index(needle)):template.index(">", template.index(needle))]
            assert 'integrity="sha384-' in tag and 'crossorigin="anonymous"' in tag, needle
        # Leaflet is lazy-loaded only when WebGL is unavailable.
        assert "leaflet.css" not in template


def test_layers_card_is_catalog_driven_and_groups_overlays():
    for value in ("buildLayerItem", "updateLayerBadges", "applyLayerOpacity", "bindUnitLevels", "layer.unit_levels", "z_order", "layer.fill_opacity"):
        assert value in SCRIPT
    assert "const colors = {" not in SCRIPT  # colours live in the catalog now
    assert "map-layer-group" in STYLES and "map-layer-badges" in STYLES
    for template in (TEMPLATE, THEME_TEMPLATE):
        assert 'id="refreshAuctionButton"' in template
        assert '<select id="poiCategories"' not in template


def test_theme_map_injects_i18n_strings_through_a_block_the_theme_renders():
    # aecs4u-theme's base.html has no i18n_data block, so a template that only
    # fills that block silently loses window._i18n.
    assert "window._i18n" in THEME_TEMPLATE.split("{% block extra_js %}", 1)[1]
    assert THEME_TEMPLATE.index("window._i18n") < THEME_TEMPLATE.index("asset_url('map-v2.js')")


def test_tile_retry_counter_only_resets_on_a_loaded_tile():
    # setTiles() emits a 'content' sourcedata event of its own. Resetting the
    # retry counter on any such event meant a 503 source was retried forever.
    handler = SCRIPT[SCRIPT.index("state.map.on('sourcedata'"):]
    handler = handler[:handler.index("});")]
    assert "event.tile?.state === 'loaded'" in handler
    assert "tileRetry.attempts[event.sourceId] = 0" in handler


def test_exhausted_tile_retries_raise_a_source_banner_instead_of_a_status_pill():
    retry = SCRIPT[SCRIPT.index("function scheduleTileRetry"):]
    retry = retry[:retry.index("tileRetry.pending.add")]
    assert "refreshSourceTileDown()" in retry
    refresh = SCRIPT[SCRIPT.index("function refreshSourceTileDown"):]
    refresh = refresh[:refresh.index("function scheduleTileRetry")]
    assert "state.sourceTileDown =" in refresh
    assert "isKnownUnavailableTileSource" in refresh
    assert "updateSourceBanner()" in refresh
    assert "function retrySourceTiles" in SCRIPT
    assert "mapSourceRetry" in SCRIPT
    assert ".map-source-banner" in STYLES
    assert ".map-status-pill:empty { display: none; }" in STYLES


def test_source_outage_is_not_reported_as_configuration_or_coverage():
    health = SCRIPT[SCRIPT.index("async function loadLayerHealth"):]
    health = health[:health.index("finally {")]
    assert "state.sourceHealthDown = payload.available === false" in health
    assert "Temporarily unavailable" in health
    assert "`Not configured${metadata}`" not in health
    # An approximate extent must not be interpreted as coverage during an outage.
    assert "!sourceDown && viewportOutside(bounds, estimatedBounds)" in SCRIPT
    # A missing catalog yields a message in the attribute table, not a blank box.
    table = SCRIPT[SCRIPT.index("async function loadTableData"):]
    assert "Layer data is temporarily unavailable." in table[:table.index("const bounds")]


def test_point_overlays_load_only_the_current_viewport():
    """Sales and auction points are bounded by the view, not the national feed."""
    # Every request for the feed carries the viewport box and a cap, and a
    # pan/zoom that leaves the loaded box refetches (debounced, abortable).
    for value in (
        "VIEWPORT_POINT_LIMIT",
        "function viewportBbox()",
        "function viewportLoaded(",
        "function bindViewportReload(",
        "function nextViewportSignal(",
        "url.searchParams.set('bbox'",
        "query.set('bbox'",
        "signal: nextViewportSignal(auctionOverlay)",
        "signal: nextViewportSignal(salesOverlay)",
        "payload.truncated",
        # Hundreds of thousands of points are not readable nationwide.
        "POINT_OVERLAY_MIN_ZOOM",
        "belowPointOverlayZoom()",
        # Vector sources stop requesting finer tiles at the catalog's cap.
        "layer.tile_max_zoom",
    ):
        assert value in SCRIPT, value
    assert "maxzoom: 22,\n      });" not in SCRIPT
    # The unbounded national request must not come back.
    assert "map-points?period=all${" not in SCRIPT
    assert "limit', '60000'" not in SCRIPT


def test_layers_card_clears_the_open_parcel_sheet_on_desktop():
    # Both cards are right-anchored; without this the Layers card (z-index 7)
    # covers the sheet's values and buttons.
    assert (
        ".direct-map-shell:has(.parcel-sheet:not([hidden])) .map-layers-card"
        " { right: calc(65px + clamp(380px, 36vw, 540px) + 12px); }"
    ) in STYLES


def test_selected_parcel_ring_is_stacked_above_its_casing():
    # Orange outlines dominate the catalog; the selection needs a white casing
    # under a dark ring and the managed layer order must include both.
    assert "id: 'selected-parcel-casing'" in SCRIPT
    assert "'selected-parcel-fill', 'selected-parcel-casing', 'selected-parcel-line'" in SCRIPT
    assert SCRIPT.index("id: 'selected-parcel-casing'") < SCRIPT.index("id: 'selected-parcel-line'")


def test_repeated_layer_controls_have_distinguishing_accessible_names():
    # Every layer row repeats the "Fill"/"Opacity" caption, and the panel has
    # eight "Refresh" buttons; each must say which layer or feature it acts on.
    assert "slider.setAttribute('aria-label', `${setting.label}: ${tr(layer.title)}`)" in SCRIPT
    refresh = re.findall(r'<button[^>]*id="(\w*[Rr]efresh\w*Button)"([^>]*)>', TEMPLATE)
    assert len(refresh) >= 8
    for button_id, attributes in refresh:
        assert "aria-label=\"{{ _('Refresh') }}: {{ _(" in attributes, button_id


def test_click_lists_every_layer_under_the_cursor_instead_of_hiding_them():
    for value in (
        "function stackedOverlayFeatures(point",
        "function showLayerStack(stack, lngLat, heading)",
        "tr('Also at this point')",
        "tr('Layers at this point')",
        "closeLayerStack();",
    ):
        assert value in SCRIPT, value
    # A parcel click still identifies the parcel first and then lists the rest;
    # the always-on administrative boundary is not listed for every click.
    assert "stackedOverlayFeatures(event.point, { skipAdministrative: true })" in SCRIPT
    assert SCRIPT.count("alsoHere();") == 3
    # Each entry reuses the existing per-layer popup rather than a second one.
    assert "showOverlayFeature(entry.layer, entry.feature, lngLat)" in SCRIPT
    assert ".map-layer-stack-item" in STYLES


def test_direct_map_exposes_favourites_on_saved_parcels():
    for token in ("parcelFavoriteButton", "shortlistFavoriteFilter"):
        assert f'id="{token}"' in TEMPLATE
    for token in ("toggleFavorite", "is_favorite", "data-shortlist-favorite", "favoritesOnly"):
        assert token in SCRIPT, token


def test_audit_2026_10_17_sheet_layout_and_overlap_rules():
    """Layout rules the audit found missing; each protects a measured failure."""
    # H1: compact chrome and a guaranteed scrolling area on short or narrow viewports.
    assert "@media (max-height: 820px), (max-width: 1024px)" in STYLES
    assert ".parcel-sheet .parcel-detail-content { min-height: 140px; }" in STYLES
    # H2: the action column and bar are hidden while the sheet is open on a phone.
    assert re.search(r"max-width: 700px\) \{\s*\.direct-map-shell:has\(\.parcel-sheet:not\(\[hidden\]\)\) \.map-utility-stack", STYLES)
    # H4: panels stop above the attribution line.
    assert "--map-attribution-clearance" in STYLES
    assert ".map-layers-card { max-height: calc(100% - 70px - var(--map-attribution-clearance)); }" in STYLES
    # M4/M5: the table and the basemap popover sit beside the sheet, not under it.
    assert ".map-table-card { right: calc(65px + var(--parcel-sheet-width) + 12px); }" in STYLES
    assert ":is(.map-basemap-popover, .map-more-popover) { --basemap-popover-gap: calc(24px + var(--parcel-sheet-width)); }" in STYLES
    # M1: unloaded sections show a placeholder rather than a bare heading.
    assert '.parcel-section[data-state="idle"] .parcel-section-body::before' in STYLES
    # L1: coarse pointers get 40-44 px targets.
    assert "@media (pointer: coarse), (max-width: 700px)" in STYLES


def test_audit_2026_10_17_auction_layers_do_not_download_everything():
    # The highlight asks the database for flagged parcels instead of paging every parcel.
    assert "flag: 'is_auction_sale'" in MAP_SCRIPT
    assert 'flag: Optional[Literal["is_auction_sale"]]' in API
    assert "flag=flag" in API
    # A progress bar that never completes was left behind when MapLibre did not
    # report the clustered source as loaded.
    assert "SALE_MARKER_SETTLE_MS" in MAP_SCRIPT
    # The server answers 503 + Retry-After while the national snapshot loads.
    assert "AUCTION_LOAD_RETRIES" in MAP_SCRIPT and "SALES_LOAD_WAIT_SECONDS" in API


def test_audit_2026_10_17_focus_search_and_labels():
    # aria-disabled keeps keyboard focus on a busy action; `disabled` drops it.
    assert "function setActionUnavailable(button, unavailable)" in MAP_SCRIPT
    assert "$('parcelSaveButton').disabled" not in MAP_SCRIPT
    # The guide hands focus back instead of leaving it on <body>.
    assert "returnFocusTo" in MAP_SCRIPT
    # A search timeout is reported, not left on "Searching…".
    assert "Search is taking too long. Try again." in MAP_SCRIPT
    # Escape closes the layers panel.
    assert "Escape closes the layers panel" in MAP_SCRIPT
    # Numbers and MapLibre controls follow the page language.
    assert "numberLocale()" in MAP_SCRIPT and "locale: maplibreLocale()" in MAP_SCRIPT
    assert "toLocaleString('it-IT'" not in MAP_SCRIPT
    # Operator wording is not shown to visitors.
    assert "administrative boundaries are not configured" not in MAP_SCRIPT


def test_audit_2026_10_17_public_pages():
    landing = (ROOT / "land_registry/templates/landing.html").read_text(encoding="utf-8")
    register = (ROOT / "land_registry/templates/theme_overrides/auth/register.html").read_text(encoding="utf-8")
    auth_css = (ROOT / "land_registry/static/css/auth.css").read_text(encoding="utf-8")
    assert "get_cadastral_stats" not in MAIN[MAIN.index("async def landing_page"):MAIN.index("@app.get(\"/cadastral-data\"")]
    assert '<meta name="description"' in landing and "<main" in landing
    # Validation messages stay hidden until the form was validated.
    assert re.search(r"\.invalid-feedback \{\s*display: none;", auth_css)
    assert "data-password-strength-label" in register
    # The Folium page template's own viewport meta must not reach the page.
    assert 'folium_map_html = re.sub(r\'<meta\\s+name="viewport"' in MAIN
    assert "@app.exception_handler(404)" in MAIN


def test_sparse_layers_explain_an_empty_view_instead_of_looking_broken():
    """Urban sections exist for ~520 municipalities; elsewhere the layer is legitimately empty."""
    assert "layer.sparse && state.map" in MAP_SCRIPT
    assert "Nothing in this view: this layer only covers part of Italy." in MAP_SCRIPT
    # The hint refreshes once tiles settle (inside the guarded idle handler), not on every idle.
    assert "state.map.on('idle', finishInitialTileLoad);" in MAP_SCRIPT
    idle = MAP_SCRIPT[MAP_SCRIPT.index("const finishInitialTileLoad = () => {"):]
    idle = idle[:idle.index("const finishInitialMapLoad")]
    assert "updateLayerBadges()" in idle and "if (!state.tilesLoading) return;" in idle
    # Popups no longer print the serving database as if it were the data provider.
    assert "layer.source || 'Source not available'" not in MAP_SCRIPT


def test_layers_card_has_a_tri_state_select_all_tick_wired_through_each_layers_handler():
    for template in (TEMPLATE, THEME_TEMPLATE):
        assert template.count('id="layersSelectAll"') == 1
        # The tick sits beside the Overlays heading, outside the re-rendered layer list.
        heading = template.index('class="map-layer-section-heading"')
        assert heading < template.index('id="layersSelectAll"') < template.index('id="mapLayerList"')
    assert "const setAllOverlays" in SCRIPT or "function setAllOverlays" in SCRIPT
    # It must reuse every layer's own change handler instead of duplicating its logic.
    assert "input.dispatchEvent(new Event('change', { bubbles: true }))" in MAP_SCRIPT
    # Nested option checkboxes (SISTER/auction highlights) are not layers.
    assert ".map-layer-item > .map-layer-row > input[type=\"checkbox\"]" in MAP_SCRIPT
    assert "box.indeterminate = on > 0 && on < inputs.length" in MAP_SCRIPT
    assert ".map-layer-select-all" in STYLES


def test_default_basemap_is_one_consistent_choice():
    # Standard OSM: one tile request per tile and native detail to z19, versus
    # Esri Light's base+labels pair that is only native to z16.
    assert "const DEFAULT_BASEMAP = 'osm'" in MAP_SCRIPT
    assert "'osm'" in MAP_SCRIPT.split("const BASEMAPS = ")[1].split(";")[0]
    for template in (TEMPLATE, THEME_TEMPLATE):
        assert '<option value="osm" selected>' in template
        assert '<option value="light" selected>' not in template


def test_parcel_selection_exports_a_sister_run_list():
    for template in (TEMPLATE, THEME_TEMPLATE):
        assert 'id="sisterBatchRunListButton"' in template
    assert "$('sisterBatchRunListButton')?.addEventListener('click', exportSisterRunList)" in MAP_SCRIPT
    # The table marker and header are what `sister batch run-list` parses.
    assert "'<!-- sister-batch-table -->'" in MAP_SCRIPT
    assert "`| ${SISTER_RUN_LIST_COLUMNS.join(' | ')} |`" in MAP_SCRIPT
    # Ids ending in -F/-T are pruned as alternatives by SISTER; both rows are wanted here.
    assert "'fabbricati' : 'terreni'" in MAP_SCRIPT


def test_sister_batch_is_a_stand_alone_window_opened_from_the_control_stack():
    for template in (TEMPLATE, THEME_TEMPLATE):
        assert 'id="sisterBatchToggle"' in template and 'aria-controls="sisterBatchCard"' in template
        assert "asset_url('sister-logo.svg')" in template
        layers = template[template.index('id="mapLayersCard"'):template.index('id="layersToggle"')]
        assert "sisterBatch" not in layers
        window = template[template.index('id="sisterBatchCard"'):template.index('id="mapLayersCard"')]
        for control in ("sisterBatchCloseButton", "sisterBatchClickButton", "sisterBatchList", "sisterBatchRunListButton"):
            assert f'id="{control}"' in window
    assert "function setSisterBatchWindowOpen(open)" in MAP_SCRIPT
    # Closing the window stops the selection tool and keeps the selected parcels.
    assert "} else if (state.sisterBatch.mode) setSisterBatchMode(null);" in MAP_SCRIPT
    assert (ROOT / "land_registry/static/sister-logo.svg").is_file()


def test_parcel_selection_can_be_appended_to_an_existing_sister_list():
    for template in (TEMPLATE, THEME_TEMPLATE):
        assert 'id="sisterBatchAppendButton"' in template
        assert re.search(r'id="sisterBatchAppendFile"[^>]*accept=".md,text/markdown"[^>]*hidden', template)
    assert "function appendToSisterRunList(text, features)" in MAP_SCRIPT
    # Rows already in the list keep their ids (SISTER's resume key) and are not added twice.
    assert "if (existingIds.has(base)) return;" in MAP_SCRIPT
    # A file without a marked table is refused instead of being rewritten.
    assert "if (!lastTable) return null;" in MAP_SCRIPT


def test_map_search_remembers_past_searches_in_the_browser_only():
    assert "const RECENT_SEARCHES_KEY = 'land-registry.map.recent-searches.v1';" in MAP_SCRIPT
    choose = MAP_SCRIPT[MAP_SCRIPT.index("function chooseSearchResult(result) {"):]
    assert choose.index("rememberSearch(result);") < choose.index("closeSearchSuggestions();")
    # Kept in local storage, bounded, and removable one by one or all at once.
    assert "window.localStorage.setItem(RECENT_SEARCHES_KEY" in MAP_SCRIPT
    assert ".slice(0, RECENT_SEARCHES_LIMIT)" in MAP_SCRIPT
    assert "tr('Clear recent searches')" in MAP_SCRIPT and "forgetSearch(result)" in MAP_SCRIPT
    # Opened by a click or ArrowDown, never by a programmatic focus.
    assert "$('mapSearchInput').addEventListener('focus'" not in MAP_SCRIPT
    assert ".map-search-recent-heading" in STYLES


def test_openfreemap_vector_basemaps_are_selectable_and_allowed():
    for option in ("positron", "bright", "liberty", "dark", "fiord", "3d"):
        assert f'<option value="ofm-{option}">' in TEMPLATE
        assert f'<option value="ofm-{option}">' in THEME_TEMPLATE
        assert f"'ofm-{option}':" in MAP_SCRIPT
    # The vector styles load from OpenFreeMap, keep the ``basemap`` id prefix
    # that switchBasemap() filters overlays by, and use the self-hosted font.
    assert "https://tiles.openfreemap.org/styles/" in MAP_SCRIPT
    assert "`basemap-ofm-${" in MAP_SCRIPT
    assert "['noto-sans-regular']" in MAP_SCRIPT
    # The 3D option tilts the camera; the other styles drop the extrusion layer.
    assert "pitch: 60" in MAP_SCRIPT
    assert "layer.id === 'building-3d' && !config.buildings3d" in MAP_SCRIPT
    # MapLibre fetches styles, tiles and sprites, so the host needs connect-src.
    assert '"https://tiles.openfreemap.org"' in MAIN


def test_map_templates_load_the_shared_detail_sheet_styles():
    # Without this stylesheet the stat strip stacks and squeezes the panel.
    for name in ("map_v2.html", "theme_overrides/map_v2.html"):
        template = (ROOT / "land_registry/templates" / name).read_text(encoding="utf-8")
        assert "/css/components/map_detail_sheet.css" in template, name


def test_served_map_template_hands_the_parcel_panel_to_the_on_demand_loader():
    # The theme override is the page actually served. A script tag there would
    # define ParcelPanel early and skip the only call that mounts it.
    for name in ("map_v2.html", "theme_overrides/map_v2.html"):
        template = (ROOT / "land_registry/templates" / name).read_text(encoding="utf-8")
        assert "data-parcel-panel-core-src=" in template, name
        assert "data-parcel-panel-script-src=" in template, name
        assert not re.search(r"<script[^>]+parcel-panel(-core)?\.js", template), name
