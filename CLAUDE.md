# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Land Registry Viewer for Italian cadastral (land registry) data. Supports file uploads (QPKG/GPKG), direct loading from a structured Italian cadastral database (local or S3), and high-performance visualization of large datasets. Built with FastAPI backend, Folium server-rendered maps, and Leaflet frontend with WebGL acceleration.

## Architecture

### Backend (FastAPI)

- **land_registry/main.py** - Application entry point, route definitions, Folium map generation, Panel/Bokeh integration
- **land_registry/routers/api.py** - All REST API endpoints (file loading, spatial analysis, datashader tiles, FGB, streaming)
- **land_registry/routers/auth.py** - Clerk JWT authentication
- **land_registry/map.py** - Core geospatial processing (QPKG extraction, polygon adjacency, global GeoDataFrame state)
- **land_registry/datashader_service.py** - Server-side tile generation using datashader for massive datasets
- **land_registry/cadastral_db.py** - CadastralDatabase class for querying parcel data
- **land_registry/config.py** - Application settings (S3, local paths, environment detection)
- **land_registry/dashboard.py** - Panel/Bokeh dashboard integration
- **land_registry/parcel_dossier.py** - Typst parcel dossier PDF (via `aecs4u-documents`; template `land_registry/documents/parcel_dossier.typ`, SVG charts in `parcel_dossier_svg.py`, route in `routers/parcel_dossier.py`). Replaces the deprecated ReportLab `parcel_report.py`; design notes and the future to-do list are in `docs/PARCEL_DOSSIER.md`

### Frontend

- **land_registry/templates/base.html** - Base template with all JS/CSS dependencies
- **land_registry/templates/index.html** - Legacy Folium upload/analysis page (`/map-legacy`)
- **land_registry/templates/map_v2.html** - Primary direct vector-tile map page (`/map`)
- **land_registry/static/map.js** - Legacy client-side map logic, Canvas fallback, zone management
- **land_registry/static/map-v2.js** - Primary MapLibre map, catalog layers, parcel search and selection
- **land_registry/map_observability.py** - Privacy-preserving map route metrics and latency buckets
- **land_registry/static/folium-interface.js** - Legacy Folium map interaction, cadastral selection, progressive loading
- **land_registry/static/webgl-renderer.js** - Optional legacy GPU renderer for explicit integrations
- **land_registry/static/progressive-loader.js** - NDJSON stream consumer for incremental layer rendering
- **land_registry/static/table-manager.js** - Tabulator table management
- **land_registry/static/styles.css** - All application styles including dark mode
- **land_registry/static/vendor/glify-browser.js** - Bundled legacy renderer dependency

### Map Architecture (Important)

The primary `/map` experience is a direct MapLibre map. It consumes the
allow-listed map catalog and MVT endpoints, loads optional layers lazily, and
uses `/map-legacy` for the complete Folium upload/analysis compatibility flow.

The compatibility map uses the Folium-rendered Leaflet pattern:
1. Server generates Folium HTML → embedded in the legacy page
2. The Leaflet map instance is accessed via `window[mapId]` where `mapId` comes from `.leaflet-container` elements
3. **`window.map` is often null** — use the Folium map pattern (`getFoliumMapInstance()`) when adding layers dynamically
4. `map.js` functions like `addGeoJsonToMap()` only work when a client-side map div exists (not in Folium mode)

## Development Strategist PoC Direction

The optional real-estate Development Strategist is at the PoC strategy stage;
see [`docs/DEVELOPMENT_STRATEGIST.md`](docs/DEVELOPMENT_STRATEGIST.md) and its
source SRS. Do not begin production module/API implementation until the PoC
has been executed and reviewed and the user supplies the Ocular workflow
contract.

- Focus the PoC on identifying and ranking opportunities with separate
  strategy profiles, explicit eligibility gates, per-criterion explanations,
  and evidence provenance. Unknown required zoning or building evidence stays
  `unverified`; do not convert it to a neutral score.
- Use Ocular workflows for imagery-based building-footprint extraction and
  preserve workflow/model version, imagery date, confidence, and manual
  corrections. Keep scoring deterministic; do not add local ML or DSE's
  optional ML/calibration paths.
- The local `aecs4u-dse` approach is design guidance only: its gates,
  explainable weighted profiles, and versioned provenance are useful, but its
  lot-specific KO rules, seven auction sub-scores, and auction `/deals` API do
  not fit cadastral parcel ranking. Do not add it as a direct dependency for
  this feature.
- Render PoC results as a separate, bounded opportunity overlay synchronized
  with the ranked list, using canonical parcel identity and existing map
  selection. Do not promote temporary results into the canonical layer
  catalog. Broader discovery should use server-side aggregation/clustering,
  not national GeoJSON in the browser.
- Builtly's public Maps / feasibility-study descriptions suggest a future
  clustered plot radar and exportable shortlist, an explicit area ledger and
  denominator, score explanations and near-tie warnings, and a separate
  assumption-driven residual-land-value study. Treat these as workflow ideas;
  map them to authoritative Italian planning definitions rather than copying
  Norwegian rules or metrics.

## Key Dependencies

- **FastAPI** (>=0.100.0) - Web framework
- **geopandas** - Geospatial data processing
- **folium** - Server-side map generation (rendered as iframe)
- **datashader** (>=0.16.0) - GPU/CPU-accelerated tile generation for large datasets
- **colorcet** (>=3.0.1) - Professional color palettes for datashader
- **panel** / **bokeh** - Dashboard tables
- **Leaflet.js** - Frontend mapping (loaded in Folium iframe)
- **Leaflet VectorGrid** - Optional MVT rendering for the PostGIS-backed cadastral overlay

## Development Commands

```bash
# Install dependencies
uv sync

# Run the development server (recommended - fast shutdown)
python run_dev.py

# Run tests
uv run pytest

# Run tests with coverage
uv run pytest --cov=land_registry --cov-report=html

# Format code
uv run black .

# Sort imports
uv run isort .
```

The dev server runs on **port 8000**. Panel/Bokeh dashboard runs on **port 5006** (embedded).

## API Endpoints

### File Upload & Processing
- `GET /` - Landing page
- `GET /map` - Main map application
- `POST /api/v1/upload-qpkg/` - Upload and process QPKG/GPKG files
- `POST /api/v1/generate-map/` - Generate static Folium map from uploads

### Cadastral Data Loading
- `GET /api/v1/map/layers` - Allow-listed canonical map-layer catalog (`/api/v1/map/catalog` is a deprecated compatibility alias)
- `GET /api/v1/map/search` - Search canonical municipalities, exact parcel references and civic addresses (accepts `query=` or `q=`; ANNCSU `kind: "address"` with `match_level`; disable with `MAP_ADDRESS_SEARCH_ENABLED=0`)
- `GET /api/v1/map/geocode` - Server-side OpenStreetMap Nominatim fallback for places/addresses (explicit submit only; cached, 1 request/s)
- `GET /api/v1/map/cadastral/{regions,provinces,municipalities,sheets,parcels}` - Hierarchy finder on `/map` ("Browse by cadastral hierarchy"); reads the regional `<region>__fogli` / `<region>__particelle` tables of the `cadastral` database, not the legacy file tree or the stats store
- `GET /api/v1/map/metrics` - Privacy-preserving map request diagnostics; returns 404 unless `MAP_PUBLIC_METRICS=1` (or another truthy value) is explicitly enabled
- `GET /api/v1/get-cadastral-structure/` - Load Italian cadastral hierarchy (cached)
- `POST /api/v1/load-cadastral-files/` - Load multiple cadastral files (parallel, returns all at once)
- `POST /api/v1/load-cadastral-files-stream/` - **Streaming** loader (NDJSON, progressive rendering)

### Reports
- `GET /api/v1/enrichment/parcel/dossier/{reference}` - Typst parcel dossier PDF built server-side (cover, summary, thematic sections, source register); `POST` accepts and ignores a panel snapshot
- `GET|POST /api/v1/enrichment/parcel/report/{reference}` - **deprecated** ReportLab dossier (sends `Deprecation` and `Link: rel=successor-version` headers)

### Spatial Analysis
- `POST /api/v1/get-adjacent-polygons/` - Find adjacent polygons using spatial predicates
- `GET /api/v1/get-attributes/` - Retrieve feature attributes

### High-Performance Visualization
- `GET /api/v1/tiles/datashader/{z}/{x}/{y}.png` - Datashader rasterized map tiles (Leaflet TileLayer compatible)
- `GET /api/v1/datashader/heatmap/{region}` - Full-region density heatmap
- `GET /api/v1/datashader/categorical/{region}` - Categorical map by field

### FlatGeobuf
- `GET /api/v1/fgb/regions` - List available FGB regions

## Operations

- `GET /health` is liveness only. `GET /ready` returns 503 when the PostGIS map source is missing, unreachable, or has no usable layer. The shared deploy workflow only probes `/health` (it shifts traffic before probing, so `ready: /ready` stays out of `.cloudrun.yml` until the map source serves `cadastral-parcels`).
- `GET /api/v1/map/search` returns 503 (not an empty 200) when the map source is down.
- `/privacy`, `/terms`, `/help`, `/contact`, `/notifications` are served from `land_registry/legal_pages.py`; set `LEGAL_CONTACT_EMAIL` to show a contact address. Review the wording before relying on it as legal text.
- Loaded map data (`_map_state`) is per browser session (`SessionScopedMapState`, max 16 live sessions); outside a request it uses a shared default.
- Rate limits (`land_registry/rate_limit.py`) are per client and per instance; tiles and static files are exempt. Tune with `RATE_LIMIT_ENABLED`, `RATE_LIMIT_PROXY_HOPS`.
- Auction/sales points (`/api/v1/sales/map-points`) come from an in-memory national snapshot loaded by one large query. The first request after a start waits at most `MAP_SALES_LOAD_WAIT_SECONDS` (12) and then gets `503 Retry-After`; a failed load backs off `MAP_SALES_FAILED_LOAD_BACKOFF_SECONDS` (60); the query limit is `MAP_SALES_LOAD_TIMEOUT_SECONDS` (300); `refresh=1` is honoured at most every `MAP_SALES_FORCED_REFRESH_MIN_SECONDS` (300). Always pass `bbox`: without it the whole national feed (~40 MB) is returned.
- The national sales read is fast only from the materialized copy `pvp.map_sale_points_local` in aecs4u-stats (`scripts/sql/pvp-map-sale-points-local-copy.sql`, run by hand). Without it the loader reads the live views, which can exceed the 300 s limit on a busy machine. After a PVP reload run `REFRESH MATERIALIZED VIEW CONCURRENTLY pvp.map_sale_points_local;` (no statement timeout). A timeout no longer falls through to the slower views.
- `GET /api/v1/map/layers/{layer}/features?flag=is_auction_sale` filters flagged parcels in the database (allow-listed columns only).
- Map tiles are cached in memory (`land_registry/tile_cache.py`): `MAP_TILE_CACHE_MB` (default 64), `MAP_TILE_CACHE_TTL_SECONDS` (default 600).
- The map's PostgreSQL schemas (`geo`, `spatial`, `facts`, `serving`) are defined by the `aecs4u-domain` migration `202610041200_land_registry_map_schemas.sql`; apply it before `scripts/apply_map_sql.py`. Census sections, maritime concessions and MPS04 points come from separate source databases (foreign tables owned by aecs4u-stats).
- Geo-entity views (`serving.geo_entity`, `serving.geo_boundary_level`, `serving.market_zone_geo`, `serving.postal_zone_geo`, `serving.cadastral_*_geo`) key each layer by country, region, province, municipality and OMI zone; they come from `202610061200_land_registry_geo_entity_views.sql`. Run `select serving.refresh_geo_entity_views();` after loading geography or zone data (pass `true` after the first refresh to avoid blocking readers).
- `python scripts/apply_map_sql.py [--dry-run]` applies the idempotent map index/statistics SQL from `scripts/sql` in order (needs `STATS_POSTGRES_DSN`).
- Deploys go through the shared Cloud Run workflow (`.github/workflows/deploy.yml` + `.cloudrun.yml`), which does not run the test suite; run `uv run pytest` before pushing. `tests/browser` is a Playwright smoke test that skips without Chromium.
- Sign-out is `POST /auth/signout`; `GET /auth/logout` only shows a confirmation form.

## Data Flow

### Classic Loading (page reload)
1. User selects files in sidebar → `loadCadastralSelection()` → POST `/api/v1/load-cadastral-files`
2. Backend loads files in parallel (ThreadPoolExecutor, max 8 workers) → stores in global state
3. Page reloads → server embeds GeoJSON in template → `loadGeoJsonData()` renders via Leaflet Canvas/SVG

### Progressive Loading (no reload)
1. User selects files → `_loadCadastralProgressive()` → POST `/api/v1/load-cadastral-files-stream/`
2. Backend streams NDJSON events: `start` → `progress` → `layer` (with GeoJSON) → `complete`
3. Frontend renders each layer on the Folium map as it arrives, shows progress overlay

### Rendering Pipeline
- **<750 features**: SVG rendering (L.geoJSON with feature interaction)
- **750+ features**: Leaflet Canvas rendering (preserves feature interaction without one SVG node per parcel)
- **100K+ features**: Datashader server-side tiles and PostGIS MVT boundaries

## Important Technical Notes

- **Global State**: Uses global `current_gdf` and `current_layers` to store active data across requests
- **Dual Map Architecture**: Folium iframe vs client-side Leaflet — see Map Architecture section above
- **Local Cadastral Data**: `/data/catasto/ITALIA/` (auto-detected in development)
- **S3 Support**: Production mode uses unsigned S3 client for cadastral data
- **WebGL**: The legacy renderer is optional and not loaded by the canonical map templates
- **ANBSC layer**: `anbsc-confiscated-assets` reads `anbsc_v2_ref.v_municipality_map` from the `anbsc` database (`ANBSC_POSTGRES_DSN`; municipality-level points, optional source). Only the `anbsc_v2_ref` export schema is a stable interface; see `docs/CANONICAL_MAP_LAYERS.md`.
- **ANNCSU data**: the civic-address map layer (`anncsu-addresses`), the address search (`land_registry/anncsu_lookup.py`) and the parcel panel's ANNCSU block read only the export schema `anncsu_v2_ref` of the `anncsu` database (`ANNCSU_POSTGRES_DSN`; views `v_address_map`, `v_address`, `v_street`, `v_municipality`, `v_region`, `v_dataset_release`). The per-region tables (`rNN__addresses` …) and the schemas `zzz_deprecated_anncsu` / `zzz_deprecated_stats_export` are deprecated and no longer read. `istat_code` there is the current ISTAT code (`legacy_istat_codes` lists superseded ones). PostGIS lives in its own `postgis` schema, so connections use `search_path = anncsu_v2_ref, postgis`. Check a deployment with `scripts/check_anncsu_address_store.py`.
- **Layer colour modes**: a `MapLayerSpec` can declare `color_modes` (`MapLayerColorMode`: `ramp` over a numeric property or exact-value `classes`) so visitors choose the entity to plot; `/map` shows a "Plot" selector, a floating legend, and keeps the choice in `?color=layer:mode`. Every mode property must be in the layer's `properties`, and new user-facing text needs an Italian `.po` entry (`tests/test_map_layers_contract.py` enforces both). EGMS ground movement (`surface-subsidence`) is the first user.

## Deployment

**All Cloud Run deployments MUST use `lighthouse cloudrun deploy`. Never use `gcloud run deploy` directly.**

```bash
lighthouse cloudrun deploy           # deploy to production
lighthouse cloudrun deploy --follow  # deploy and stream logs
```
- **Panel Integration**: Bokeh dashboard embedded via `server_document()` (run in thread pool to avoid blocking)
