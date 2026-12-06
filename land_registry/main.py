from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.gzip import GZipMiddleware
import asyncio
import base64
import gzip
import hashlib
import html as html_lib
from html.parser import HTMLParser
import json
import logging
import os
import re
import secrets
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlencode, urlsplit
import duckdb
import pandas as pd
from typing import Optional

from land_registry.cadastral_utils import load_cadastral_structure, get_cadastral_stats
from land_registry import stats_service
from land_registry.file_availability_db import file_availability_db
from land_registry.i18n import LocaleMiddleware, detect_locale, make_gettext, contextvar_gettext, translation_map
from land_registry.map import get_current_gdf, map_generator
from land_registry.rate_limit import RateLimitMiddleware
from land_registry.map_observability import MapMetricsMiddleware, map_metrics
from land_registry.dependencies import MapSessionMiddleware, _map_state
from land_registry.routers.api import api_router
from land_registry.routers.api_v2 import router as api_v2_router
from land_registry.routers.api_keys import router as api_keys_router
from land_registry.routers.auth_pages import router as auth_pages_router
from land_registry.routers.enrichment import enrichment_router
from land_registry.routers.parcel_dossier import parcel_dossier_router
from land_registry.routers.documents import router as documents_router
from land_registry.routers.notifications import router as notifications_router
from land_registry.cadastral_purchases import is_purchase_admin
from land_registry.routers.cadastral_purchases import router as cadastral_purchases_router
from land_registry.routers.api import account_workspace_snapshot, load_account_preferences
from land_registry.routers.auth import get_current_user_optional
from land_registry.legal_pages import PAGE_KEYS, build_page
from land_registry.map_layers import color_mode_strings, get_map_layer_source, map_layer_catalog
from land_registry.service_health import ServiceHealthMiddleware, service_health_snapshot
from land_registry.consumer import install_land_registry_consumer
from land_registry.source_catalog import PARCEL_API_FIELD_CATALOG, SOURCE_CATALOG
from land_registry.models import UserPreferences
from land_registry.parcel_feature_gates import PARCEL_ALERTS_ENABLED
from land_registry.s3_storage import get_s3_storage
from land_registry.config import (
    app_settings,
    panel_settings,
    get_panel_url,
    db_settings,
    public_api_settings,
)
from land_registry.models import HealthResponse, TableDataResponse, ServiceUnavailableResponse

# Import aecs4u-auth for authentication setup (optional)
from land_registry.core.clerk import _AUTH_AVAILABLE

if _AUTH_AVAILABLE:
    from aecs4u_auth import (
        setup_auth,
        AuthConfig,
        get_auth_config,
        create_clerk_router,
        configure_user_integration,
        set_password_verify_callback,
    )
    from aecs4u_auth.middleware import SecurityHeadersMiddleware

    # This app adds a nonce to each inline script and hashes its inline event
    # handlers, so the shared default does not need blanket inline/eval access.
    # Keep only the external sources used by this app and add protections that
    # are safe for the production origin.
    _csp_directives = []
    for _directive in SecurityHeadersMiddleware.DEFAULT_CSP.split(";"):
        _parts = _directive.split()
        if not _parts:
            continue
        _name, *_sources = _parts
        if _name.lower() == "script-src":
            _sources = [
                source for source in _sources
                if source not in {"'unsafe-inline'", "'unsafe-eval'", "blob:"}
                and source not in {"https://cdn.tailwindcss.com", "https://maps.googleapis.com"}
            ]
        elif _name.lower() in {"style-src", "connect-src"}:
            _sources = [
                source for source in _sources
                if source not in {"https://cdn.tailwindcss.com", "https://maps.googleapis.com"}
            ]
            if _name.lower() == "style-src":
                _sources = [source for source in _sources if source != "https://fonts.googleapis.com"]
        elif _name.lower() == "font-src":
            _sources = [
                source for source in _sources
                if source not in {"https://fonts.googleapis.com", "https://fonts.gstatic.com"}
            ]
        _csp_directives.append(" ".join([_name, *_sources]))
    if not any(item.startswith("object-src ") for item in _csp_directives):
        _csp_directives.append("object-src 'none'")
    if not app_settings.debug and "upgrade-insecure-requests" not in _csp_directives:
        _csp_directives.append("upgrade-insecure-requests")
    SecurityHeadersMiddleware.DEFAULT_CSP = "; ".join(_csp_directives)
    try:
        # Newer aecs4u-auth versions re-export this factory at package level;
        # older compatible versions keep it in the local router module.
        from aecs4u_auth import create_local_auth_router
    except ImportError:
        try:
            from aecs4u_auth.routers.local import create_local_auth_router
        except ImportError:
            # Some older installations have Clerk support but no local-auth
            # router. Keep the public app routes available; local sign-in is
            # unavailable until the declared aecs4u-auth dependency is synced.
            from fastapi import APIRouter

            def create_local_auth_router(*, prefix="/auth"):
                return APIRouter()
    try:
        from land_registry import local_auth
        _LOCAL_AUTH_AVAILABLE = True
    except (ImportError, AttributeError):
        # The Clerk portion of aecs4u-auth can run without the local-auth
        # integration. Older installed auth packages may not expose the
        # SQLAlchemy user model expected by this application's adapter.
        local_auth = None
        _LOCAL_AUTH_AVAILABLE = False
else:
    _LOCAL_AUTH_AVAILABLE = False

    def get_auth_config():
        return SimpleNamespace(clerk_publishable_key="")

# Import aecs4u-theme (optional)
try:
    from aecs4u_theme import ThemeConfig, setup_theme
    _THEME_AVAILABLE = True
except ImportError:
    _THEME_AVAILABLE = False

# Configure logging
logging.basicConfig(
    level=logging.INFO if not app_settings.debug else logging.DEBUG,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
# Datashader enables compiler DEBUG logging when the application runs in
# debug mode. Those messages contain Numba's generated IR and can produce
# megabytes of output during the first tile warm-up; retain warnings/errors
# while keeping normal application diagnostics readable.
logging.getLogger("datashader.compiler").setLevel(logging.WARNING)
logging.getLogger("numba").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)
_READY_MAP_HEALTH_TIMEOUT_SECONDS = 3


def _consume_health_task_exception(task: asyncio.Task) -> None:
    """Retrieve a cancelled readiness task's eventual exception without logging noise."""
    if not task.cancelled():
        task.exception()

# Panel server configuration (from settings)
PANEL_HOST = panel_settings.panel_host
PANEL_PORT = panel_settings.panel_port
PANEL_BASE_URL = get_panel_url()
PANEL_DASHBOARD_URL = get_panel_url(panel_settings.panel_dashboard_route)

# Panel table URLs (currently all point to same dashboard)
PANEL_MAP_TABLE_URL = get_panel_url(panel_settings.panel_map_table_route)
PANEL_ADJACENCY_TABLE_URL = get_panel_url(panel_settings.panel_adjacency_table_route)
PANEL_MAPPING_TABLE_URL = get_panel_url(panel_settings.panel_mapping_table_route)

# Panel server management
_panel_server = None  # Will hold the Bokeh Server instance
_panel_thread: Optional[threading.Thread] = None
_panel_ioloop = None
_panel_probe_cache: tuple[float, bool] = (0.0, False)


def _panel_websocket_origins() -> list[str]:
    """Return configured app origins that the embedded Panel server may trust."""
    origins = list(panel_settings.panel_websocket_origins)
    origins.extend([
        f"{PANEL_HOST}:{app_settings.port}",
        f"localhost:{app_settings.port}",
        f"{PANEL_HOST}:{PANEL_PORT}",
        f"localhost:{PANEL_PORT}",
    ])

    # The app may be published behind a proxy on a host or port different
    # from LAND_REGISTRY_PORT. Trust only that configured public origin; do not
    # infer WebSocket access from arbitrary incoming Host headers.
    public_url = (app_settings.public_base_url or "").strip()
    if public_url:
        try:
            parsed = urlsplit(public_url)
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                hostname = parsed.hostname.lower()
                if ":" in hostname and not hostname.startswith("["):
                    hostname = f"[{hostname}]"
                default_port = 443 if parsed.scheme == "https" else 80
                origin = hostname if parsed.port in {None, default_port} else f"{hostname}:{parsed.port}"
                origins.append(origin)
        except ValueError:
            logger.warning("Ignoring invalid public base URL for Panel WebSocket origins")

    return list(dict.fromkeys(origin for origin in origins if origin))


async def _panel_embed_available() -> bool:
    """Check the optional local Panel endpoint with a short cached probe."""
    global _panel_probe_cache
    now = asyncio.get_running_loop().time()
    if now - _panel_probe_cache[0] < 5:
        return _panel_probe_cache[1]
    if not app_settings.debug:
        _panel_probe_cache = (now, False)
        return False
    try:
        import httpx

        async with httpx.AsyncClient(timeout=0.4, follow_redirects=False) as client:
            response = await client.get(PANEL_BASE_URL)
        available = 200 <= response.status_code < 400
    except Exception as exc:
        logger.debug("Panel endpoint probe failed: %s", exc)
        available = False
    _panel_probe_cache = (asyncio.get_running_loop().time(), available)
    return available
_panel_already_running = False  # Track if we're reusing an existing server


def _panel_server_document(url: str):
    """Build a legacy Panel embed only when its debug-only route is requested."""
    from bokeh.embed import server_document

    return server_document(url)


def _is_port_in_use(host: str, port: int) -> bool:
    """Check if a port is already in use."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((host, port))
            return False
    except OSError:
        # Restricted runtimes may deny socket creation itself, before bind()
        # is reached. Treat the probe as inconclusive and let the actual
        # Panel server decide whether it can bind, rather than aborting the
        # entire FastAPI startup with an empty-reply connection failure.
        return False


def _run_panel_server_blocking():
    """
    Run Panel server in a blocking manner (runs in separate thread).
    Stores references for proper cleanup.
    """
    global _panel_server, _panel_ioloop
    try:
        import panel as pn
        from tornado.ioloop import IOLoop
        from land_registry.dashboard import TEMPLATE

        logger.info(f"Starting Panel server on {PANEL_HOST}:{PANEL_PORT}")

        websocket_origins = _panel_websocket_origins()

        # Create a new IOLoop for this thread
        _panel_ioloop = IOLoop(make_current=True)

        # Use pn.serve which returns a Server instance when threaded=False
        _panel_server = pn.serve(
            {"dashboard": TEMPLATE},
            port=PANEL_PORT,
            address=PANEL_HOST,
            allow_websocket_origin=websocket_origins,
            show=panel_settings.panel_show,
            threaded=False,  # We manage threading ourselves
            start=True,  # Start the server
            session_token_expiration=86400,  # 24 hours to avoid token expiration errors
        )
    except OSError as e:
        if "Address already in use" in str(e):
            # Port is in use - likely from a previous hot-reload
            logger.warning(f"Panel port {PANEL_PORT} already in use - will reuse existing server")
        else:
            logger.error(f"Panel server failed: {e}", exc_info=True)
            raise
    except Exception as e:
        logger.error(f"Panel server failed: {e}", exc_info=True)
        raise


def _stop_panel_server():
    """
    Stop the Panel server gracefully.
    """
    global _panel_server, _panel_ioloop, _panel_thread

    if _panel_server is not None:
        try:
            logger.info("Stopping Panel server...")
            # Stop the server
            _panel_server.stop()
            _panel_server = None
            logger.info("Panel server stopped")
        except Exception as e:
            logger.error(f"Error stopping Panel server: {e}", exc_info=True)

    if _panel_ioloop is not None:
        try:
            # Stop the IOLoop - this will cause the thread to exit
            _panel_ioloop.add_callback(_panel_ioloop.stop)
            _panel_ioloop = None
        except Exception as e:
            logger.error(f"Error stopping Panel IOLoop: {e}", exc_info=True)

    if _panel_thread is not None and _panel_thread.is_alive():
        try:
            # Wait for thread to finish
            _panel_thread.join(timeout=5.0)
            if _panel_thread.is_alive():
                logger.warning("Panel thread did not stop gracefully")
            else:
                logger.info("Panel thread stopped")
        except Exception as e:
            logger.error(f"Error joining Panel thread: {e}", exc_info=True)
        finally:
            _panel_thread = None


async def _health_check_panel() -> bool:
    """
    Health check for Panel server with retry logic.
    Returns True if Panel server is accessible, False otherwise.
    """
    import httpx

    max_retries = int(panel_settings.panel_startup_timeout / panel_settings.panel_startup_retry_delay)

    for attempt in range(max_retries):
        try:
            async with httpx.AsyncClient(timeout=panel_settings.panel_health_check_timeout, follow_redirects=True) as client:
                response = await client.get(PANEL_BASE_URL)
                # Accept 200 (OK), 302 (redirect), or 3xx (redirects) as success
                if response.status_code in (200, 302) or (300 <= response.status_code < 400):
                    logger.info(f"Panel server health check passed (attempt {attempt + 1}/{max_retries}, status {response.status_code})")
                    logger.info(f"Panel server accessible at {PANEL_BASE_URL}")
                    return True
                else:
                    logger.debug(f"Panel server returned status {response.status_code} (attempt {attempt + 1}/{max_retries})")
        except Exception as e:
            logger.debug(f"Panel health check attempt {attempt + 1}/{max_retries} failed: {e}")

        if attempt < max_retries - 1:
            await asyncio.sleep(panel_settings.panel_startup_retry_delay)

    logger.error(f"Panel server health check failed after {max_retries} attempts")
    return False


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan context manager for FastAPI app.
    Manages Panel server startup/shutdown and resource cleanup.
    """
    global _panel_thread, _panel_already_running

    # ========== STARTUP ==========
    logger.info(f"Starting {app_settings.app_name} v{app_settings.app_version}")
    # Compile the small, commonly visited static-page templates before the
    # first request so their cold response does not pay the Jinja load cost.
    try:
        for template_name in ("legal.html", "not_found.html", "landing.html"):
            templates.env.get_template(template_name)
    except Exception:
        logger.warning("Static page templates could not be preloaded", exc_info=True)

    # Initialize the repository-owned PostgreSQL application tables only when
    # the existing deployment explicitly enables Neon. SQLite remains the
    # default compatibility path for local/offline operation.
    if db_settings.use_neon and db_settings.database_url:
        try:
            from land_registry.database import init_database

            await init_database()
            logger.info("PostgreSQL application schema initialized")
        except Exception as e:
            logger.error("PostgreSQL application schema initialization failed", exc_info=True)
            # Keep public/read-only routes available; protected PostgreSQL
            # writes will fail rather than silently falling back to SQLite.
            logger.warning(f"PostgreSQL-backed application writes may be unavailable: {e}")

    # Local email/password auth (AUTH_MODE=clerk_and_local) shares the same
    # Neon database as the app; skip it entirely when no Postgres is
    # configured (local mode then has no accounts to sign in with).
    if _LOCAL_AUTH_AVAILABLE and db_settings.use_neon and db_settings.database_url:
        try:
            local_auth.init_engine(local_auth.to_asyncpg_url(db_settings.database_url))
            await local_auth.ensure_user_table()
            logger.info("Local auth user table ready")
        except Exception as e:
            logger.error("Local auth database initialization failed", exc_info=True)
            logger.warning(f"Local (non-Clerk) sign-in will be unavailable: {e}")

    # Check if Panel server is already running (e.g., from a previous hot-reload)
    if app_settings.debug and _is_port_in_use(PANEL_HOST, PANEL_PORT):
        logger.info(f"Panel port {PANEL_PORT} already in use - checking if it's accessible...")
        # Try a health check to see if it's our Panel server
        panel_ready = await _health_check_panel()
        if panel_ready:
            logger.info("Existing Panel server is healthy - reusing it")
            _panel_already_running = True
        else:
            # Port is bound but server not responding - wait for it to be released
            logger.warning("Port in use but Panel not responding - waiting for release...")
            _panel_already_running = False
            # Wait up to 5 seconds for the port to be released
            for i in range(10):
                await asyncio.sleep(0.5)
                if not _is_port_in_use(PANEL_HOST, PANEL_PORT):
                    logger.info("Port released, proceeding with startup")
                    break
            else:
                logger.warning("Port still in use after waiting - will try to start anyway")
    else:
        _panel_already_running = False

    # Start Panel server only if not already running
    if app_settings.debug and not _panel_already_running:
        _panel_thread = threading.Thread(
            target=_run_panel_server_blocking,
            name="PanelServer",
            daemon=True  # Ensures thread stops when main process exits
        )
        _panel_thread.start()
        logger.info("Panel server thread started")

        # Wait for Panel server to be ready with health checks
        panel_ready = await _health_check_panel()

        if not panel_ready:
            # If we can't start Panel, continue anyway but log warning
            # This allows the main app to function without Panel dashboard
            logger.warning("Panel server failed to start - continuing without dashboard")
            # Don't raise - let the app run without Panel
            # raise RuntimeError("Panel server failed to start")

    # Pay datashader/numba's one-time JIT compile cost (~7s) in the background
    # so the first real cadastral boundary tile request doesn't stall on it.
    try:
        from land_registry.dependencies import get_datashader_registry

        service = get_datashader_registry().get_service()
        warmup = getattr(service, "warmup_jit", None)
        if callable(warmup) and getattr(service, "available", True):
            asyncio.create_task(asyncio.to_thread(warmup))
        else:
            logger.info("Datashader JIT warm-up skipped: optional dependencies unavailable")
    except Exception as e:
        logger.warning(f"Could not schedule datashader JIT warm-up (non-fatal): {e}")

    try:
        from land_registry.map_layers import start_map_search_warmup

        start_map_search_warmup()
    except Exception as e:
        logger.warning(f"Could not schedule map search pool warm-up (non-fatal): {e}")

    try:
        from land_registry.map_layers import warm_low_zoom_map_tiles

        asyncio.create_task(warm_low_zoom_map_tiles())
    except Exception as e:
        logger.warning(f"Could not schedule low-zoom map tile warm-up (non-fatal): {e}")

    try:
        from land_registry.pvp_sales import warm_pvp_sales

        asyncio.create_task(warm_pvp_sales())
    except Exception as e:
        logger.warning(f"Could not schedule PVP sales warm-up (non-fatal): {e}")

    if app_settings.debug:
        logger.info(f"Application startup complete - Panel server ready at {PANEL_DASHBOARD_URL}")
    else:
        logger.info("Application startup complete - Panel server disabled outside debug mode")

    assistant_mcp_server = getattr(app.state, "assistant_mcp_server", None)
    if assistant_mcp_server is not None:
        # Mounted ASGI sub-app lifespans are not entered by Starlette's mount;
        # the shared MCP SDK session manager must be owned by this app.
        async with assistant_mcp_server.session_manager.run():
            yield
    else:
        yield

    # ========== SHUTDOWN ==========
    logger.info("Shutting down application...")

    # Stop Panel server gracefully (only if we started it)
    if not _panel_already_running:
        _stop_panel_server()
    else:
        logger.info("Keeping existing Panel server running (for hot-reload)")

    # Close database connections
    try:
        file_availability_db.close_connection()
        logger.info("Database connections closed")
    except Exception as e:
        logger.error(f"Error closing database: {e}", exc_info=True)

    if db_settings.use_neon and db_settings.database_url:
        try:
            from land_registry.database import get_async_db

            await get_async_db().close()
            logger.info("PostgreSQL application connection pool closed")
        except Exception as e:
            logger.error(f"Error closing PostgreSQL application pool: {e}", exc_info=True)

    if _LOCAL_AUTH_AVAILABLE:
        try:
            await local_auth.dispose_engine()
            logger.info("Local auth database connection closed")
        except Exception as e:
            logger.error(f"Error closing local auth database connection: {e}", exc_info=True)

    try:
        from land_registry.dependencies import get_datashader_registry

        get_datashader_registry().close()
        logger.info("Datashader resources closed")
    except Exception as e:
        logger.error(f"Error closing datashader resources: {e}", exc_info=True)

    # Clear S3 client cache
    try:
        s3_storage = get_s3_storage()
        if hasattr(s3_storage, '_client') and s3_storage._client:
            s3_storage._client = None
        logger.info("S3 client cleared")
    except Exception as e:
        logger.error(f"Error clearing S3 client: {e}", exc_info=True)

    try:
        from land_registry.map_layers import close_map_layer_source

        await close_map_layer_source()
        logger.info("Canonical map-layer database resources closed")
    except Exception as e:
        logger.error(f"Error closing canonical map-layer resources: {e}", exc_info=True)

    logger.info("Application shutdown complete")


# Create FastAPI app with lifespan
app = FastAPI(
    title=app_settings.app_name,
    version=app_settings.app_version,
    debug=app_settings.debug,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    swagger_ui_parameters={
        "docExpansion": "none",
        "defaultModelsExpandDepth": -1,
        "defaultModelExpandDepth": -1,
    },
)

# If the shared assistant distribution or MCP host configuration is unavailable,
# keep the web app running and leave the MCP mount absent. Other UI/API routes do
# not depend on MCP startup.
try:
    from land_registry.assistant.mcp_server import create_land_registry_mcp_app

    _assistant_mcp_server, _assistant_mcp_app = create_land_registry_mcp_app()
    app.state.assistant_mcp_server = _assistant_mcp_server
    app.mount("/mcp", _assistant_mcp_app, name="land-registry-mcp")
except (ImportError, RuntimeError, ValueError) as exc:
    app.state.assistant_mcp_server = None
    logger.warning("Land Registry MCP server is unavailable: %s", exc)

# aecs4u_auth's SecurityHeadersMiddleware (added below by setup_auth) stamps
# every response with Cross-Origin-Resource-Policy: same-origin, which blocks
# the cadastral tile endpoint from being embedded as a Leaflet TileLayer on
# real-estates' sales map (a different origin) — browsers reject the <img>
# load with ERR_BLOCKED_BY_RESPONSE.NotSameOrigin even though CORS headers are
# fine. Added *before* setup_auth() so it wraps outermost and runs last on the
# way out, letting it override that one header for just this public,
# non-sensitive tile route without loosening CORP anywhere else.
class _CadastralTileCorpMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (
            scope["path"].startswith("/api/v1/tiles/cadastral-boundaries/")
            or scope["path"].startswith("/api/v1/tiles/map-layers/")
        ):
            async def send_wrapper(message):
                if message["type"] == "http.response.start":
                    headers = [
                        (k, v) for k, v in message["headers"]
                        if k.lower() != b"cross-origin-resource-policy"
                    ]
                    headers.append((b"cross-origin-resource-policy", b"cross-origin"))
                    message["headers"] = headers
                await send(message)
            await self.app(scope, receive, send_wrapper)
        else:
            await self.app(scope, receive, send)


app.add_middleware(_CadastralTileCorpMiddleware)
app.add_middleware(ServiceHealthMiddleware)


class _StaticCacheMiddleware:
    """Set conservative HTML caching and immutable caching for stamped assets.

    ``asset_url`` stamps every asset with ``?v=<mtime-size>``, so a versioned
    URL can never go stale and is cached for a year. Unversioned requests keep
    revalidating through the ETag StaticFiles already sends. HTML can contain
    account state or locale-specific copy, so it is never shared or retained.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            is_static = scope["path"].startswith("/static/")
            versioned = b"v=" in scope.get("query_string", b"")

            async def send_wrapper(message):
                if message["type"] == "http.response.start":
                    headers = list(message["headers"])
                    header_map = {key.lower(): value for key, value in headers}
                    if is_static and message.get("status") == 200:
                        headers = [(key, value) for key, value in headers if key.lower() != b"cache-control"]
                        value = b"public, max-age=31536000, immutable" if versioned else b"no-cache"
                        headers.append((b"cache-control", value))
                    elif header_map.get(b"content-type", b"").lower().startswith(b"text/html") \
                        and b"cache-control" not in header_map:
                        headers.append((b"cache-control", b"private, no-store"))
                    message["headers"] = headers
                await send(message)

            await self.app(scope, receive, send_wrapper)
        else:
            await self.app(scope, receive, send)


app.add_middleware(_StaticCacheMiddleware)
# Inner to the session middleware that setup_auth() installs below.
app.add_middleware(MapSessionMiddleware)
app.add_middleware(RateLimitMiddleware)


class _MapPermissionsPolicyMiddleware:
    """Allow the map's explicit Locate action to use same-origin geolocation.

    aecs4u-auth intentionally disables geolocation globally. The direct map is
    the one page that presents a user-initiated location control, so narrow the
    exception to its HTML routes while keeping all other features disabled.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] in {"/map", "/map-v2"}:
            async def send_wrapper(message):
                if message["type"] == "http.response.start":
                    headers = [
                        (key, value) for key, value in message["headers"]
                        if key.lower() != b"permissions-policy"
                    ]
                    headers.append((b"permissions-policy", b"geolocation=(self), microphone=(), camera=(), payment=(), usb=(), magnetometer=(), gyroscope=(), accelerometer=()"))
                    message["headers"] = headers
                await send(message)
            await self.app(scope, receive, send_wrapper)
            return
        await self.app(scope, receive, send)


class _TrimCspHeaderMiddleware:
    """Strip trailing whitespace from the Content-Security-Policy header.

    aecs4u-auth serialises each directive as ``f"{name} {' '.join(sources)}"``,
    so a directive without sources (``upgrade-insecure-requests``) ends with a
    space. h11, which uvicorn uses, rejects such a header value, and every
    response then fails with a dropped connection.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                message["headers"] = [
                    (key, value.rstrip()) if key.lower() == b"content-security-policy" else (key, value)
                    for key, value in message.get("headers", [])
                ]
            await send(message)

        await self.app(scope, receive, send_wrapper)


class _InlineEventHandlerCollector(HTMLParser):
    """Collect exact, rendered inline event-handler source strings."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.handlers: set[str] = set()

    def handle_starttag(self, tag, attrs):
        for name, value in attrs:
            if name and name.lower().startswith("on") and value is not None:
                self.handlers.add(value)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


class _HtmlScriptPolicyMiddleware:
    """Nonce inline scripts and allow only the rendered event-handler hashes.

    Legacy templates use inline event attributes. CSP's ``unsafe-hashes`` lets
    those exact, template-authored handlers keep working without granting
    arbitrary inline script execution. HTML is buffered so compressed and
    streaming template responses receive a matching body and policy.
    """

    _SCRIPT_TAG = re.compile(
        rb"(<script\b)(?![^>]*\bnonce\s*=)(?![^>]*\bsrc\s*=)([^>]*>)",
        re.IGNORECASE,
    )
    _PANEL_TABLE_PATHS = {"/map_table", "/adjacency_table", "/mapping_table"}

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        nonce = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        scope.setdefault("state", {})["csp_nonce"] = nonce
        response_start = None
        response_body: list[bytes] = []

        async def send_wrapper(message):
            nonlocal response_start, response_body
            if message["type"] == "http.response.start":
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"x-frame-options"
                ]
                headers.append((b"x-frame-options", b"SAMEORIGIN"))
                message = dict(message)
                message["headers"] = headers
                content_type = next(
                    (value.lower() for key, value in message.get("headers", []) if key.lower() == b"content-type"),
                    b"",
                )
                if b"text/html" not in content_type:
                    await send(message)
                    return
                response_start = message
                response_body = []
                return

            if message["type"] == "http.response.body" and response_start is not None:
                response_body.append(message.get("body", b""))
                if message.get("more_body", False):
                    return

                headers = list(response_start.get("headers", []))
                values = {key.lower(): value for key, value in headers}
                encoded_body = b"".join(response_body)
                encoding = values.get(b"content-encoding", b"").lower()
                try:
                    body = gzip.decompress(encoded_body) if encoding == b"gzip" else encoded_body
                    source = body.decode("utf-8")
                    # Panel's Tabulator renderer is a ReactiveHTML widget and
                    # Panel currently compiles its renderer with new Function.
                    # Keep that compatibility permission on the authenticated
                    # table pages only, and only when the response embeds the
                    # live Panel autoloader. Public pages and Panel-down
                    # fallbacks retain the strict script policy.
                    allow_panel_eval = (
                        scope.get("path") in self._PANEL_TABLE_PATHS
                        and b"/autoload.js" in body
                    )
                    collector = _InlineEventHandlerCollector()
                    collector.feed(source)
                    hashes = {
                        "'sha256-" + base64.b64encode(hashlib.sha256(handler.encode("utf-8")).digest()).decode("ascii") + "'"
                        for handler in collector.handlers
                    }
                    body = self._SCRIPT_TAG.sub(
                        lambda match: match.group(1) + b' nonce="' + nonce.encode("ascii") + b'"' + match.group(2),
                        body,
                    )
                    for index, (key, value) in enumerate(headers):
                        if key.lower() == b"content-security-policy":
                            headers[index] = (
                                key,
                                self._strict_script_policy(
                                    value, nonce, hashes, allow_panel_eval=allow_panel_eval
                                ).encode("latin-1"),
                            )
                    if encoding == b"gzip":
                        body = gzip.compress(body, mtime=0)
                except (UnicodeDecodeError, OSError, EOFError, ValueError) as exc:
                    logger.error("Could not apply HTML script policy: %s", exc)
                    await send(response_start)
                    await send({"type": "http.response.body", "body": encoded_body, "more_body": False})
                    response_start = None
                    response_body = []
                    return

                headers = [
                    (key, value)
                    for key, value in headers
                    if key.lower() not in {b"content-length", b"etag", b"content-md5"}
                ]
                headers.append((b"content-length", str(len(body)).encode("ascii")))
                response_start = dict(response_start)
                response_start["headers"] = headers
                await send(response_start)
                await send({"type": "http.response.body", "body": body, "more_body": False})
                response_start = None
                response_body = []
                return

            await send(message)

        await self.app(scope, receive, send_wrapper)

    @staticmethod
    def _strict_script_policy(
        policy: bytes,
        nonce: str,
        hashes: set[str],
        *,
        allow_panel_eval: bool = False,
    ) -> str:
        """Remove blanket inline permission and scope Panel's eval need to its table embeds."""
        directives = [item.strip() for item in policy.decode("latin-1").split(";") if item.strip()]
        result: list[str] = []
        found_script_src = False
        found_script_attr = False
        hash_sources = sorted(hashes)

        def keep_source(source: str) -> bool:
            parsed = urlsplit(source)
            host = (parsed.hostname or "").lower()
            if host not in {"127.0.0.1", "localhost", "::1"}:
                return True
            panel_host = PANEL_HOST.lower()
            panel_origins = {
                f"http://{panel_host}:{PANEL_PORT}", f"ws://{panel_host}:{PANEL_PORT}",
                f"http://localhost:{PANEL_PORT}", f"ws://localhost:{PANEL_PORT}",
            }
            return bool(app_settings.debug and source.rstrip("/") in panel_origins)

        for directive in directives:
            parts = directive.split()
            name = parts[0].lower()
            if name in {"script-src", "script-src-elem"}:
                sources = [
                    item for item in parts[1:]
                    if item not in {"'unsafe-inline'", "'unsafe-eval'"}
                    and not item.startswith("'nonce-")
                    and keep_source(item)
                ]
                sources.insert(1 if sources and sources[0] == "'self'" else 0, f"'nonce-{nonce}'")
                if allow_panel_eval and name == "script-src":
                    sources.append("'unsafe-eval'")
                result.append(" ".join([parts[0], *sources]))
                found_script_src = found_script_src or name == "script-src"
            elif name == "connect-src":
                result.append(" ".join([parts[0], *(item for item in parts[1:] if keep_source(item))]))
            elif name == "script-src-attr":
                sources = [item for item in parts[1:] if item != "'unsafe-inline'"]
                if hash_sources:
                    if "'unsafe-hashes'" not in sources:
                        sources.append("'unsafe-hashes'")
                    sources.extend(token for token in hash_sources if token not in sources)
                else:
                    sources = ["'none'"]
                result.append(" ".join([parts[0], *sources]))
                found_script_attr = True
            else:
                result.append(directive)

        if not found_script_src:
            sources = ["'self'", f"'nonce-{nonce}'", *hash_sources]
            if allow_panel_eval:
                sources.append("'unsafe-eval'")
            result.append(" ".join(["script-src", *sources]))
        if not found_script_attr:
            result.append(
                " ".join(["script-src-attr", "'unsafe-hashes'", *hash_sources])
                if hash_sources else "script-src-attr 'none'"
            )
        return "; ".join(result)


app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)
app.add_middleware(MapMetricsMiddleware, metrics=map_metrics)

# Setup authentication using aecs4u-auth (if available)
if _AUTH_AVAILABLE:
    # The embedded Panel/Bokeh dashboard (map_table, adjacency_table,
    # mapping_table, and the map's Attribute Table) bootstraps itself by
    # XHR-ing autoload.js from the local Panel server, which then injects
    # <script src="http://127.0.0.1:5006/...bokeh...js"> tags and opens a
    # WebSocket back to it. aecs4u_auth's default CSP has no entry for that
    # loopback origin under connect-src *or* script-src, so the browser
    # silently blocks first the XHR and then the Bokeh/Panel script tags,
    # and every one of those pages renders blank. Extend both directives for
    # just that origin rather than loosening the policy generally.
    _panel_origin = f"127.0.0.1:{PANEL_PORT}"
    _auth_config_kwargs = dict(
        site_id="land-registry",
        site_name=app_settings.app_name,
        # Override default redirect URLs for this app
        clerk_after_sign_in_url="/map",
        clerk_after_sign_up_url="/map",
    )
    # Local (non-Clerk) accounts live in aecs4u-auth's shared users table in
    # this app's own Neon database — see land_registry/local_auth.py. Without
    # Postgres configured, aecs4u-auth falls back to its packaged SQLite
    # default, which is fine for pure-Clerk local/offline runs.
    _auth_db_url = (
        local_auth.to_asyncpg_url(db_settings.database_url)
        if _LOCAL_AUTH_AVAILABLE and local_auth
        else None
    )
    if _auth_db_url:
        _auth_config_kwargs["database_url"] = _auth_db_url
    _panel_csp_connect = []
    _panel_csp_script = []
    if app_settings.debug:
        _panel_csp_connect = [f"http://{_panel_origin}", f"ws://{_panel_origin}"]
        _panel_csp_script = [f"http://{_panel_origin}"]
    setup_auth(
        app,
        config=AuthConfig(**_auth_config_kwargs),
        include_routes=True,
        mount_static=True,
        setup_exception_handlers=True,
        security_headers_csp_extend={
            "connect-src": [
                *_panel_csp_connect,
                "https://nominatim.openstreetmap.org",
                # MapLibre fetches basemap raster tiles with fetch(), so the
                # tile hosts must be allowed here, not only under img-src.
                "https://server.arcgisonline.com",
                "https://services.arcgisonline.com",
                "https://tile.openstreetmap.org",
                # OpenFreeMap vector styles, tiles, sprites and raster relief.
                "https://tiles.openfreemap.org",
                "https://mt1.google.com",
                "https://cartodb-basemaps-a.global.ssl.fastly.net",
            ],
            "script-src": _panel_csp_script,
        },
    )
    # AUTH_MODE=clerk_and_local: accept either a Clerk session or a local
    # password (get_current_user tries Clerk first, then falls back to the
    # local session/JWT only when these callbacks are registered).
    if _LOCAL_AUTH_AVAILABLE and local_auth:
        configure_user_integration(
            lookup_by_clerk_id=local_auth.lookup_by_clerk_id,
            create_from_clerk=local_auth.create_from_clerk,
            lookup_by_username=local_auth.lookup_by_username,
            lookup_by_id=local_auth.lookup_by_id,
        )
        set_password_verify_callback(local_auth.verify_local_password)
else:
    logger.warning("aecs4u-auth not installed - running without authentication")

# Set this app's brand name and read the remaining aecs4u-theme settings from env.
_theme_setup = None
if _THEME_AVAILABLE:
    # templates_dir points at a directory containing ONLY the theme templates we
    # deliberately override, never at land_registry/templates itself: the theme
    # ships its own base.html and landing.html, and putting our templates first
    # in the search path would silently shadow them for theme-rendered pages.
    _theme_overrides_dir = Path(__file__).parent / "templates" / "theme_overrides"
    _theme_setup = setup_theme(
        app,
        # Use the visitor's system font stack instead of requesting Inter and
        # Lexend from Google Fonts on every theme-rendered page.
        config=ThemeConfig(site_name="Land Registry", fonts_css_url=""),
        static_url_path="/static/aecs4u-theme",
        templates_dir=_theme_overrides_dir,
    )
    # Share purchase partials with the fallback map without exposing the app's
    # base.html to the theme loader.
    from jinja2 import ChoiceLoader, FileSystemLoader, PrefixLoader

    _theme_setup.templates.env.loader = ChoiceLoader([
        _theme_setup.templates.env.loader,
        PrefixLoader({
            "partials": FileSystemLoader(_theme_overrides_dir.parent / "partials"),
            "land_registry": FileSystemLoader(_theme_overrides_dir.parent),
        }),
    ])
else:
    logger.warning("aecs4u-theme not installed - running without theme package")

def _sidebar_enabled(user) -> bool:
    """The theme's left sidebar is shown to admin users only."""
    return user is not None and is_purchase_admin(user)


# Locale detection middleware (cookie → Accept-Language → default 'it')
app.add_middleware(LocaleMiddleware)

# Register map-specific policy middleware after setup_auth() and the other
# middleware: Starlette places later registrations outermost, so each can set
# its narrow response policy after aecs4u-auth adds the global headers.
app.add_middleware(_MapPermissionsPolicyMiddleware)
app.add_middleware(_HtmlScriptPolicyMiddleware)
# Outermost, so it sees the final CSP header whatever layer produced it.
app.add_middleware(_TrimCspHeaderMiddleware)

# Include HTML auth pages (login/register forms) at /auth prefix
# These provide GET endpoints for browser-accessible pages
app.include_router(auth_pages_router, prefix="/auth", tags=["auth"])

# Include Clerk API routes (/auth/clerk/session, /auth/clerk/logout, /auth/clerk/callback)
# These are the backend endpoints that clerk-auth.js calls for session sync and logout
if _AUTH_AVAILABLE:
    _clerk_pair = create_clerk_router()
    app.include_router(_clerk_pair.api_router, tags=["auth"])
    # GET /auth/clerk/callback lives on the page router: Google (and any other
    # Clerk sign-in) returns there to turn the Clerk session into an app session.
    app.include_router(_clerk_pair.page_router, tags=["auth"])

    # POST /auth/login + /auth/logout for local (non-Clerk) accounts — the
    # theme's login form falls back to these when Clerk isn't shown, and
    # they back AUTH_MODE=clerk_and_local's local-session path.
    app.include_router(create_local_auth_router(prefix="/auth"), tags=["auth"])

# Include the API router with /api/v1 prefix
app.include_router(api_router, prefix="/api/v1")
app.include_router(api_keys_router, prefix="/api/v1", tags=["public-api-keys"])
app.include_router(api_v2_router, prefix="/api/v2", tags=["public-api-v2"])
app.include_router(cadastral_purchases_router, prefix="/api/v1")

# Use the shared billing services; the cadastral router owns its scoped checkout
# and awaits fulfillment during signed callbacks so failed delivery is retried.
from aecs4u_billing import BillingConfig, setup_billing

setup_billing(
    app,
    config=BillingConfig(site_id="land-registry", site_name="AECS4U Land Registry"),
    include_billing_routes=False,
    include_webhook_routes=False,
    register_default_webhook_handlers=False,
    start_usage_tracking=False,
)

# Parcel enrichment backed by aecs4u-stats (ISTAT reference data, OSM POIs).
# land_registry/routers/enrichment.py directly re-registers six handler
# functions imported from aecs4u_stats.web.enrichment (bulletin, fires, risks,
# parcel bbox/comune listings, fogli) instead of maintaining its own duplicate
# implementations — see docs/AECS4U_STATS_CONSOLIDATION_PLAN.md. Mounting the
# whole upstream router here instead was tried and reverted: it registers
# duplicate OpenAPI operation IDs and a colliding `EnrichmentDatasetStatus`
# schema name for every path land-registry already overrides.
app.include_router(enrichment_router, prefix="/api/v1/enrichment", tags=["enrichment"])
# The Typst dossier is declared before the deprecated ReportLab routes would match, and shares their prefix.
app.include_router(parcel_dossier_router, prefix="/api/v1/enrichment", tags=["enrichment"])
app.include_router(documents_router, prefix="/api/v1", tags=["documents"])
app.include_router(notifications_router, prefix="/api/v1", tags=["notifications"])

root_folder = os.path.dirname(__file__)

# Get absolute paths for static files and templates
static_dir = os.path.join(root_folder, "static")
templates_dir = os.path.join(root_folder, "templates")

# Ensure directories exist
if not os.path.exists(static_dir):
    logger.warning(f"Static directory not found at {static_dir}")
if not os.path.exists(templates_dir):
    logger.warning(f"Templates directory not found at {templates_dir}")

# Legacy Panel/Bokeh table embeds are debug-only. Mount their package assets
# only in that mode so normal app imports do not load Panel or Bokeh.
if app_settings.debug:
    import panel as pn

    _panel_dist_dir = os.path.join(os.path.dirname(pn.__file__), "dist")
    if os.path.exists(_panel_dist_dir):
        app.mount("/static/extensions/panel", StaticFiles(directory=_panel_dist_dir), name="panel-extensions")
    else:
        logger.warning(f"Panel dist directory not found at {_panel_dist_dir} - embedded Panel tables may be missing styling/widgets")

# Serve static files (HTML, CSS, JS) with absolute path
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")
else:
    logger.error("Static files directory not found - static content will not be served")

# SISTER and other sibling apps use these focused assets and cadastral routes
# through the same-origin /land-registry mount.
install_land_registry_consumer(app, prefix="/land-registry")

templates = Jinja2Templates(directory=templates_dir)
templates.env.globals["_"] = contextvar_gettext
# locale is passed per-request in template context (set by each route handler)


async def _require_private_template(request: Request, user=Depends(get_current_user_optional)) -> None:
    """Redirect signed-out visitors to login before rendering a private page."""
    if user is not None:
        return
    target = request.url.path
    if request.url.query:
        target = f"{target}?{request.url.query}"
    next_url = quote(target, safe="/")
    raise HTTPException(
        status_code=302,
        detail="Authentication required",
        headers={"Location": f"/auth/login?next={next_url}"},
    )


@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(_require_private_template)])
async def private_openapi_schema():
    return JSONResponse(app.openapi())


@app.get("/docs", response_class=HTMLResponse, include_in_schema=False, dependencies=[Depends(_require_private_template)])
async def private_swagger_docs(request: Request):
    locale = detect_locale(request)
    gettext = make_gettext(locale)
    swagger_js_url = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14/swagger-ui-bundle.js"
    swagger_css_url = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.17.14/swagger-ui.css"
    response = get_swagger_ui_html(
        openapi_url="/openapi.json",
        title=f"{gettext('API reference')} · Land Registry",
        swagger_js_url=swagger_js_url,
        swagger_css_url=swagger_css_url,
        swagger_favicon_url="/favicon.ico",
        swagger_ui_parameters={"validatorUrl": None},
    )
    page = response.body.decode("utf-8")
    page = page.replace("<html>", f'<html lang="{locale}">', 1)
    page = page.replace(
        f'<link type="text/css" rel="stylesheet" href="{swagger_css_url}">',
        f'<link type="text/css" rel="stylesheet" href="{swagger_css_url}" '
        'integrity="sha384-wxLW6kwyHktdDGr6Pv1zgm/VGJh99lfUbzSn6HNHBENZlCN7W602k9VkGdxuFvPn" '
        'crossorigin="anonymous">',
        1,
    )
    page = page.replace(
        f'<script src="{swagger_js_url}"></script>',
        f'<script src="{swagger_js_url}" '
        'integrity="sha384-wmyclcVGX/WhUkdkATwhaK1X1JtiNrr2EoYJ+diV3vj4v6OC5yCeSu+yW13SYJep" '
        'crossorigin="anonymous"></script>',
        1,
    )
    page = page.replace(
        "</head>",
        '<meta name="description" content="Land Registry API reference">'
        f'<link rel="stylesheet" href="{asset_url("css/api-docs.css")}"></head>',
        1,
    )
    page = page.replace(
        "<body>",
        '<body><main id="main-content" class="api-docs-page">'
        f'<h1>{html_lib.escape(gettext("Land Registry API"))}</h1>',
        1,
    )
    page = page.replace("</body>", "</main></body>", 1)
    return HTMLResponse(content=page, status_code=response.status_code)


@app.get("/redoc", response_class=HTMLResponse, include_in_schema=False, dependencies=[Depends(_require_private_template)])
async def private_redoc_docs(request: Request):
    locale = detect_locale(request)
    gettext = make_gettext(locale)
    redoc_js_url = "https://cdn.redoc.ly/redoc/v2.5.0/bundles/redoc.standalone.js"
    response = get_redoc_html(
        openapi_url="/openapi.json",
        title=f"{gettext('API reference')} · Land Registry",
        redoc_js_url=redoc_js_url,
        redoc_favicon_url="/favicon.ico",
        with_google_fonts=False,
    )
    page = response.body.decode("utf-8").replace("<html>", f'<html lang="{locale}">', 1)
    page = page.replace(
        "</head>",
        '<meta name="description" content="Land Registry API reference">'
        f'<link rel="stylesheet" href="{asset_url("css/api-docs.css")}"></head>',
        1,
    )
    page = page.replace(
        "<body>",
        '<body><main id="main-content" class="api-docs-page">'
        f'<h1>{html_lib.escape(gettext("Land Registry API"))}</h1>',
        1,
    )
    page = page.replace("</redoc>", "</redoc></main>", 1)
    page = page.replace(
        f'<script src="{redoc_js_url}"> </script>',
        f'<script src="{redoc_js_url}" '
        'integrity="sha384-4vOjrBu7SuDWXcAw1qFznVLA/sKL+0l4nn+J1HY8w7cpa6twQEYuh4b0Cwuo7CyX" '
        'crossorigin="anonymous"> </script>',
        1,
    )
    return HTMLResponse(content=page, status_code=response.status_code)


def public_base_url(request: Request) -> str:
    """Use the configured HTTPS origin for public URLs behind TLS proxies."""
    configured = (app_settings.public_base_url or "").strip().rstrip("/")
    if configured:
        parsed = urlsplit(configured)
        if parsed.scheme == "https" and parsed.netloc and not parsed.query and not parsed.fragment:
            return configured
    return str(request.base_url).rstrip("/")


@app.get("/.well-known/security.txt", include_in_schema=False)
async def security_txt(request: Request):
    base_url = public_base_url(request)
    expires = (datetime.now(timezone.utc) + timedelta(days=180)).replace(microsecond=0)
    return PlainTextResponse(
        "\n".join(
            (
                "Contact: mailto:security@aecs4u.com",
                f"Expires: {expires.isoformat().replace('+00:00', 'Z')}",
                "Preferred-Languages: en, it",
                f"Canonical: {base_url}/.well-known/security.txt",
                "",
            )
        ),
        media_type="text/plain",
    )


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt(request: Request):
    base_url = public_base_url(request)
    return PlainTextResponse(
        "User-agent: *\n"
        "Disallow: /\n"
        "Allow: /.well-known/security.txt$\n"
        "Allow: /landing$\n"
        "Allow: /privacy$\n"
        "Allow: /terms$\n"
        "Allow: /help$\n"
        "Allow: /contact$\n"
        "Allow: /data-sources$\n"
        "Allow: /manifest.json$\n"
        "Allow: /static/\n"
        f"Sitemap: {base_url}/sitemap.xml\n",
        media_type="text/plain",
    )


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml(request: Request):
    base_url = public_base_url(request)
    public_paths = ("/landing", "/privacy", "/terms", "/help", "/contact", "/data-sources")
    urls = "".join(
        f"<url><loc>{html_lib.escape(base_url + path, quote=True)}</loc></url>"
        for path in public_paths
    )
    return Response(
        content=(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f"{urls}"
            "</urlset>"
        ),
        media_type="application/xml",
    )


@app.get("/manifest.json", include_in_schema=False)
async def web_manifest():
    return JSONResponse(
        {
            "name": "Land Registry",
            "short_name": "Land Registry",
            "description": "Search Italian municipalities and cadastral parcels.",
            "start_url": "/map",
            "scope": "/",
            "display": "standalone",
            "background_color": "#f7f8fa",
            "theme_color": "#1a5490",
            "icons": [
                {
                    "src": "/static/land-registry-icon.svg",
                    "sizes": "any",
                    "type": "image/svg+xml",
                    "purpose": "any",
                },
                {
                    "src": "/static/land-registry-icon-192.png",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": "/static/land-registry-icon-512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any maskable",
                }
            ],
        },
        media_type="application/manifest+json",
        headers={"Cache-Control": "public, max-age=3600"},
    )


def _asset_version(relative_path: str) -> str:
    """Cache-busting token for one static file, derived from its mtime.

    StaticFiles sends an ETag but no Cache-Control, so browsers fall back to
    heuristic caching and will happily serve a stale script for a long time
    without revalidating.  That silently withholds every frontend fix until the
    user hard-refreshes.  A version in the query string makes the URL itself
    change when the file does, which no cache can ignore.

    The token uses nanosecond mtime and size so it also changes during local
    development without requiring a process restart.
    """
    try:
        normalized = str(relative_path or "").strip().lstrip("/")
        if normalized.startswith("static/"):
            normalized = normalized[7:]
        root = Path(static_dir).resolve()
        asset = (root / normalized).resolve()
        if root != asset and root not in asset.parents:
            return "0"
        metadata = asset.stat()
        return f"{metadata.st_mtime_ns:x}-{metadata.st_size:x}"
    except (OSError, ValueError):
        return "0"


def asset_url(relative_path: str) -> str:
    """Versioned URL for a static asset owned by this app."""
    normalized = str(relative_path or "").strip().lstrip("/")
    if normalized.startswith("static/"):
        normalized = normalized[7:]
    return f"/static/{normalized}?v={_asset_version(normalized)}"


templates.env.globals["asset_url"] = asset_url
if _theme_setup is not None:
    # Theme-rendered pages use the theme package's Jinja environment. Expose
    # the application's cache-busting helper there as well, so map assets are
    # invalidated consistently across both template stacks.
    _theme_setup.templates.env.globals["asset_url"] = asset_url


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(
        Path(__file__).parent / "static" / "favicon.ico",
        media_type="image/vnd.microsoft.icon",
    )


@app.get("/health", response_model=HealthResponse)
async def health_check():
    """Health check endpoint for Cloud Run"""
    return {"status": "healthy", "service": "land-registry"}


@app.get("/ready", include_in_schema=False)
async def readiness_check():
    """Readiness probe: 503 when the canonical map source cannot serve tiles.

    ``/health`` is a liveness check and stays green while the process runs.
    This one answers whether the app can do its core job, so an uptime check
    or load balancer does not treat a map without data as healthy.
    """
    source = get_map_layer_source()
    headers = {"Cache-Control": "no-store"}
    required_ids = {"cadastral-parcels"}

    def unavailable(reason: str) -> JSONResponse:
        components = service_health_snapshot()
        components["canonical_map"] = {"status": "degraded", "required": True}
        degraded_components = sorted(
            name for name, component in components.items()
            if component["status"] == "degraded"
        )
        return JSONResponse(
            {
                "status": "unavailable",
                "service": "land-registry",
                "reason": reason,
                "components": components,
                "degraded_components": degraded_components,
            },
            status_code=503,
            headers=headers,
        )

    if not source.available:
        return unavailable("map source not configured")
    health_task = None
    try:
        health_task = asyncio.create_task(source.health(layer_ids=required_ids))
        completed, _ = await asyncio.wait(
            {health_task}, timeout=_READY_MAP_HEALTH_TIMEOUT_SECONDS
        )
        if not completed:
            health_task.cancel()
            health_task.add_done_callback(_consume_health_task_exception)
            logger.warning(
                "Readiness check exceeded %.1f seconds", _READY_MAP_HEALTH_TIMEOUT_SECONDS
            )
            return unavailable("map source unreachable")
        layers = health_task.result()
    except asyncio.CancelledError:
        if health_task is not None and not health_task.done():
            health_task.cancel()
            health_task.add_done_callback(_consume_health_task_exception)
        raise
    except Exception as exc:  # connection refused, auth failure, query error...
        logger.warning("Readiness check failed: %s", exc)
        return unavailable("map source unreachable")
    required_layers = [layer for layer in layers if layer.get("id") in required_ids]
    available = {layer["id"] for layer in required_layers if layer.get("available")}
    unavailable = sorted(layer["id"] for layer in required_layers if not layer.get("available"))
    # Readiness means the application's core cadastral workflow can answer.
    # Other published layers may be optional, but a healthy unrelated layer
    # cannot stand in for the parcel source.
    missing_required = sorted(required_ids - available)
    ready = not missing_required
    components = service_health_snapshot()
    components["canonical_map"] = {
        "status": "available" if ready else "degraded",
        "required": True,
    }
    degraded_components = sorted(
        name for name, component in components.items()
        if component["status"] == "degraded"
    )
    body = {
        "status": "ready" if ready else "unavailable",
        "service": "land-registry",
        "components": components,
        "degraded_components": degraded_components,
        "layers_available": len(available),
        "layers_unavailable": unavailable,
        "layers_required": sorted(required_ids),
        "layers_required_unavailable": missing_required,
    }
    return JSONResponse(body, status_code=200 if ready else 503, headers=headers)


async def _build_main_map_shell_context(request: Request) -> dict:
    """Build shared template context for the canonical map shell.

    This is async so expensive map/data preparation can run off the event loop.
    """
    # Optional ?lat=&lng=&zoom= permalink state (e.g. shared/bookmarked links).
    # Falls back to the default Rome view when absent or malformed.
    map_center = [41.9028, 12.4964]
    map_zoom = 6
    try:
        lat_param = request.query_params.get("lat")
        lng_param = request.query_params.get("lng")
        if lat_param is not None and lng_param is not None:
            lat, lng = float(lat_param), float(lng_param)
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                map_center = [lat, lng]
        zoom_param = request.query_params.get("zoom")
        if zoom_param is not None:
            zoom = int(float(zoom_param))
            # Keep permalink restoration aligned with the Leaflet map and
            # cadastral overlays, which intentionally support overzoom to 22.
            if 5 <= zoom <= 22:
                map_zoom = zoom
    except (TypeError, ValueError):
        pass
    # Get current data status
    current_gdf = get_current_gdf()
    has_data = current_gdf is not None and not current_gdf.empty

    # NOTE: _sync_to_panel is disabled as it can cause deadlock due to param watchers
    # blocking the async event loop when self.version += 1 triggers Panel recompute.
    # Data sync happens via API endpoints instead.

    # Convert current data to GeoJSON if available. GeoPandas serialization is
    # CPU-heavy for large selections, so keep it off the async event loop.
    geojson_data = None
    if current_gdf is not None and not current_gdf.empty:
        geojson_data = await asyncio.to_thread(
            lambda: json.loads(current_gdf.to_json())
        )

    # Cadastral features are rendered by the client from window.geoJsonData.
    # Embedding them in Folium as well duplicates the payload and parse cost.
    folium_map = await asyncio.to_thread(
        map_generator.create_comprehensive_map,
        cadastral_geojson=None,
        cadastral_layers=None,
        auction_geojson=None,  # Could add auction data here
        center=map_center,  # Rome, Italy by default; overridable via ?lat=&lng=
        zoom=map_zoom,
    )

    # Inject Folium HTML directly into the page (not as srcdoc iframe).
    # An srcdoc iframe creates a separate browsing context, which prevents
    # folium-interface.js from finding `.leaflet-container` or `window[mapId]`
    # — breaking both polygon rendering and map controls.
    # Browsers handle nested <html>/<body> tags from Folium's output gracefully
    # (treat them as parse errors and absorb content into the parent document),
    # so Leaflet initialises in the parent window where all JS expects it.
    folium_map_html = folium_map.get_root().render()
    # Folium's page template carries its own viewport meta (maximum-scale=1,
    # user-scalable=no) which, embedded in this page, blocks pinch-zoom.
    folium_map_html = re.sub(r'<meta\s+name="viewport"[^>]*>', "", folium_map_html, flags=re.IGNORECASE)

    # Load cadastral statistics without blocking concurrent map/API requests.
    stats = await asyncio.to_thread(get_cadastral_stats)
    regions_available = await asyncio.to_thread(_cadastral_regions_available)

    locale = detect_locale(request)
    gt = make_gettext(locale)

    # JS-side translated strings (injected as window._i18n via i18n_data block)
    i18n_strings = {
        "0 polygons selected": gt("0 polygons selected"),
        "1 polygon selected": gt("1 polygon selected"),
        "{n} polygons selected": gt("{n} polygons selected"),
        "No polygons loaded": gt("No polygons loaded"),
        "{n} polygons on map": gt("{n} polygons on map"),
        "Loading...": gt("Loading..."),
        "Preparing...": gt("Preparing..."),
        "Loading auction listings…": gt("Loading auction listings…"),
        "Refreshing auction listings…": gt("Refreshing auction listings…"),
        "Loading sales…": gt("Loading sales…"),
        "Refreshing sales…": gt("Refreshing sales…"),
        "Preparing auction data…": gt("Preparing auction data…"),
        "Preparing sales data…": gt("Preparing sales data…"),
        "Downloading map records…": gt("Downloading map records…"),
        "Reading map records…": gt("Reading map records…"),
        "Preparing sale markers…": gt("Preparing sale markers…"),
        "Drawing sale markers…": gt("Drawing sale markers…"),
        "Updating auction markers…": gt("Updating auction markers…"),
        "{n} MB received": gt("{n} MB received"),
        "{n} of {total} records": gt("{n} of {total} records"),
        "{n} tasks in progress": gt("{n} tasks in progress"),
        "Retrying in {n}s": gt("Retrying in {n}s"),
        "Saving parcel…": gt("Saving parcel…"),
        "Loading shortlist…": gt("Loading shortlist…"),
        "Loading auction details…": gt("Loading auction details…"),
        "Loading parcel…": gt("Loading parcel…"),
        "Loading parcel details…": gt("Loading parcel details…"),
        "Finding parcel…": gt("Finding parcel…"),
        "Searching…": gt("Searching…"),
        "Looking for adjacent parcels…": gt("Looking for adjacent parcels…"),
        "Loading attribute table…": gt("Loading attribute table…"),
        "Loading layer catalog…": gt("Loading layer catalog…"),
        "Loading polygon footprints…": gt("Loading polygon footprints…"),
        "Loading SISTER records…": gt("Loading SISTER records…"),
        "Loading points of interest…": gt("Loading points of interest…"),
        "Loading fire detections…": gt("Loading fire detections…"),
        "Loading weather alerts…": gt("Loading weather alerts…"),
        "Loading map tiles…": gt("Loading map tiles…"),
        "0 files": gt("0 files"),
        "0 features": gt("0 features"),
        "No data loaded": gt("No data loaded"),
        "Analyzing spatial relationships...": gt("Analyzing spatial relationships..."),
        "No zones saved yet.": gt("No zones saved yet."),
        "No zones match the search.": gt("No zones match the search."),
        "Sales": gt("Sales"),
        "Rents": gt("Rents"),
        "Invalid zone in mapping link": gt("Invalid zone in mapping link"),
        "Invalid workflow in mapping link": gt("Invalid workflow in mapping link"),
        "Zone #{id} unavailable or not accessible": gt("Zone #{id} unavailable or not accessible"),
        "Select region…": gt("Select region…"),
        "Select province…": gt("Select province…"),
        "Select municipality…": gt("Select municipality…"),
        "Select a municipality before searching.": gt("Select a municipality before searching."),
        "No results": gt("No results"),
        # Sidebar selection summary (map.js updateSelectionSummary)
        "Selected:": gt("Selected:"),
        "region": gt("region"),
        "regions": gt("regions"),
        "province": gt("province"),
        "provinces": gt("provinces"),
        "municipality": gt("municipality"),
        "municipalities": gt("municipalities"),
        "file type": gt("file type"),
        "file types": gt("file types"),
        "Total files:": gt("Total files:"),
        "Files breakdown:": gt("Files breakdown:"),
        "files": gt("files"),
        "No files found for this selection": gt("No files found for this selection"),
        # Adiacenza panel (folium-interface.js)
        "Method:": gt("Method:"),
        "0 polygons found": gt("0 polygons found"),
        "1 polygon found": gt("1 polygon found"),
        "{n} polygons found": gt("{n} polygons found"),
        "{n} features in {m} layers loaded": gt("{n} features in {m} layers loaded"),
        "{n} polygon layers loaded": gt("{n} polygon layers loaded"),
        # Progressive load overlay (progressive-loader.js)
        "Loading Cadastral Data": gt("Loading Cadastral Data"),
        "Loading: {file}": gt("Loading: {file}"),
        "{n} / {m} files": gt("{n} / {m} files"),
        # Vista Tabella toolbar/pagination (table-manager.js)
        "Filter by column...": gt("Filter by column..."),
        "Sort by column...": gt("Sort by column..."),
        "Showing {start} to {end} of {total} entries": gt("Showing {start} to {end} of {total} entries"),
    }

    return {
        "request": request,
        "_": gt,
        "locale": locale,
        "i18n_strings": i18n_strings,
        "folium_map_html": folium_map_html,
        "geojson_data": geojson_data,
        "has_data": has_data,
        "total_regions": stats['total_regions'],
        "total_provinces": stats['total_provinces'],
        "total_municipalities": stats['total_municipalities'],
        "total_files": stats['total_files'],
        "cadastral_structure_available": regions_available,
        "carto_enabled": map_generator.controls_manager.settings.carto_enabled,
        "carto_api_key": map_generator.controls_manager.settings.carto_api_key,
        "clerk_publishable_key": get_auth_config().clerk_publishable_key,
    }


def _cadastral_regions_available() -> bool:
    """True when ``/api/v1/get-regions/`` has a source (the local file tree or the structure JSON).

    ``get_cadastral_stats`` can report regions from other sources (FlatGeobuf),
    so it is not a safe proxy: the region list endpoint answers 404 without one.
    """
    from land_registry.cadastral_utils import list_local_cadastral_regions

    try:
        return bool(list_local_cadastral_regions()) or bool(load_cadastral_structure())
    except Exception:
        return False


async def _serve_legacy_map_shell(request: Request):
    """Render the Folium/upload compatibility map."""
    context = await _build_main_map_shell_context(request)
    context.pop("request", None)  # starlette 1.x injects request automatically
    return templates.TemplateResponse(request, "index.html", context)


@app.get("/map", response_class=HTMLResponse, dependencies=[Depends(_require_private_template)])
async def serve_map_shell(request: Request, user=Depends(get_current_user_optional)):
    """Serve the direct map and redirect retired compatibility query modes."""
    if request.query_params.get("legacy") == "1" or request.query_params.get("view") == "mapping":
        params = [
            (key, value)
            for key, value in request.query_params.multi_items()
            if key not in {"legacy", "view"}
        ]
        if request.query_params.get("view") == "mapping" and not any(key == "panel" for key, _ in params):
            params.append(("panel", "table"))
        target = "/map" + (f"?{urlencode(params)}" if params else "")
        return RedirectResponse(url=target, status_code=308)
    return await serve_direct_map(request, user)


@app.get(
    "/map-legacy",
    response_class=HTMLResponse,
    deprecated=True,
    dependencies=[Depends(_require_private_template)],
)
async def serve_legacy_map_shell(request: Request):
    """Redirect the retired compatibility page to the canonical map."""
    params = [
        (key, value)
        for key, value in request.query_params.multi_items()
        if key not in {"legacy", "view"}
    ]
    if request.query_params.get("view") == "mapping" and not any(key == "panel" for key, _ in params):
        params.append(("panel", "table"))
    target = "/map" + (f"?{urlencode(params)}" if params else "")
    response = RedirectResponse(url=target, status_code=308)
    response.headers["Deprecation"] = "true"
    response.headers["Link"] = '</map>; rel="successor-version"'
    return response


@app.get("/map-v2", include_in_schema=False)
async def redirect_map_v2(request: Request):
    """Keep old bookmarks working while exposing a single canonical map URL."""
    query = f"?{request.url.query}" if request.url.query else ""
    return RedirectResponse(url=f"/map{query}", status_code=308)


async def serve_direct_map(request: Request, user=Depends(get_current_user_optional)):
    """Serve the direct, vector-tile map experience.

    The deprecated Folium/upload compatibility page now redirects to this
    canonical map, which provides the supported map and attribute-table tools.
    """
    locale = detect_locale(request)
    request.state.locale = locale
    gettext = make_gettext(locale)
    i18n_strings = translation_map(locale)
    i18n_strings.update({
        key: gettext(key)
        for key in (
            "Universities", "Schools", "Kindergartens", "Supermarkets", "Shops",
            "Pharmacies", "Hospitals", "Public transport", "Parks", "Restaurants",
            "Red alert", "Orange alert", "Yellow alert", "No alert", "Unavailable", "Alert area",
            "Administrative", "Administrative boundaries", "Cadastral", "Market", "Risk", "Demographics", "Territory",
            "Opacity", "Fill", "Show CAP labels", "Partial coverage: {layers}", "Zoom in: visible from zoom {n}",
            "Plot", "Zoom in to level {n} to see this layer.", "Legend",
            *color_mode_strings(),
            "Outside coverage: {note}", "Up to {n} features per tile", "Default",
            "Administrative statistics are not configured.", "Turn on Sales to load administrative statistics.",
            "No statistics metrics available.", "Coverage not reported", "Approximate data extent",
            "Outside the estimated data extent; coverage may vary.", "Map table moved into the map.",
            "Filter layers", "No layers match this search.", "Showing recent search results while the service recovers.",
            "Showing cached municipality data from the last 15 minutes.",
            "Collapse parcel details", "Expand parcel details", "Loading · retry after {n}s",
            "Sales data is still loading. Try again shortly.", "Nearby auction sales are unavailable.",
            "Unavailable", "Available", "Not available",
            "This table is not available in the current map. Use the parcel analysis tools instead.",
            *(layer["title"] for layer in map_layer_catalog()),
        )
    })
    context = {
        "_": gettext,
        "locale": locale,
        "public_base_url": public_base_url(request),
        "i18n_strings": i18n_strings,
        "carto_enabled": map_generator.controls_manager.settings.carto_enabled,
        "carto_api_key": map_generator.controls_manager.settings.carto_api_key,
        "clerk_publishable_key": get_auth_config().clerk_publishable_key,
        "signed_in": user is not None,
        "parcel_alerts_enabled": PARCEL_ALERTS_ENABLED,
        "login_redirect_url": "/map",
        # The sales service remains the source of truth for sale records. The
        # same-origin proxy keeps the direct map usable when both services run
        # locally, while deployments can point it at their sales host.
        "sales_map_points_url": "/api/v1/sales/map-points",
        "sales_geo_layers_url": "/api/v1/sales/geo-layers" if os.getenv("LAND_REGISTRY_SALES_GEO_LAYERS_URL", "").strip() else "",
    }
    if _theme_setup is not None:
        # The shared theme's preload+onload font swap can miss its load event
        # on a warm cache, leaving an unused-preload warning on this map page.
        # Keep the same font URL but load it as a stylesheet directly; leave
        # Bootstrap and icon CDN configuration untouched.
        theme_context = _theme_setup.config.get_template_context()
        theme_assets = dict(theme_context.get("theme_assets") or {})
        map_fonts_css = theme_assets.get("fonts_css") if theme_context.get("use_cdn_assets") else ""
        theme_assets["fonts_css"] = ""
        context["theme_assets"] = theme_assets
        context["map_fonts_css"] = map_fonts_css
        # The direct map is the first map surface migrated to the shared
        # aecs4u-theme shell. The legacy route intentionally keeps the app's
        # original template stack for upload/analysis compatibility.
        return _theme_setup.render(
            "map_v2.html", request, user=user, sidebar_enabled=_sidebar_enabled(user), **context,
        )
    context["request"] = request
    return templates.TemplateResponse(request, "map_v2.html", context)


@app.get("/map/embed", response_class=HTMLResponse, dependencies=[Depends(_require_private_template)])
async def serve_embedded_cadastral_map(request: Request, user=Depends(get_current_user_optional)):
    """Preview the reusable cadastral-map component used by sibling apps."""
    if _theme_setup is None:
        return HTMLResponse("The shared cadastral map component requires aecs4u-theme.", status_code=503)
    request.state.locale = detect_locale(request)
    return _theme_setup.render(
        "map_embed.html",
        request,
        user=user,
        sidebar_enabled=_sidebar_enabled(user),
        api_base="/land-registry/api",
        static_base="/land-registry/static",
    )


@app.get(
    "/omi/valuation",
    response_class=HTMLResponse,
    name="omi_valuation",
    dependencies=[Depends(_require_private_template)],
)
async def serve_omi_valuation_page(
    request: Request,
    comune: Optional[str] = None,
    zona: Optional[str] = None,
    user=Depends(get_current_user_optional),
):
    """Render OMI quote ranges for one municipality and one OMI zone."""
    if _theme_setup is None:
        return HTMLResponse("The OMI valuation page requires aecs4u-theme.", status_code=503)

    locale = detect_locale(request)
    request.state.locale = locale
    gettext = make_gettext(locale)
    normalized_comune = (comune or "").strip().upper()
    normalized_zona = (zona or "").strip().upper()
    search_submitted = bool(normalized_comune or normalized_zona)
    error_message = None
    quotes_payload = {}
    quotes = []
    response_status = 200

    if search_submitted and not (normalized_comune and normalized_zona):
        error_message = gettext("Enter both a municipality code and an OMI zone.")
        response_status = 422
    elif len(normalized_comune) > 24 or len(normalized_zona) > 24:
        error_message = gettext("The municipality code and OMI zone must be 24 characters or fewer.")
        response_status = 422
    elif search_submitted:
        if not stats_service.omi_db_available_public():
            error_message = gettext("OMI data are temporarily unavailable.")
            response_status = 503
        else:
            try:
                result = await stats_service.aget_omi_quotes(normalized_comune, zona=normalized_zona)
                quotes_payload = result if isinstance(result, dict) else {}
                rows = quotes_payload.get("quotes")
                quotes = rows if isinstance(rows, list) else []
            except Exception:
                logger.exception(
                    "OMI valuation page lookup failed for comune=%s zona=%s",
                    normalized_comune,
                    normalized_zona,
                )
                error_message = gettext("Could not load OMI quotes right now.")
                response_status = 503

    response = _theme_setup.render(
        "omi_valuation.html",
        request,
        user=user,
        sidebar_enabled=_sidebar_enabled(user),
        _=gettext,
        locale=locale,
        page_title=gettext("OMI valuation by zone"),
        comune=normalized_comune,
        zona=normalized_zona,
        search_submitted=search_submitted,
        error_message=error_message,
        quotes=quotes,
        source=quotes_payload.get("source"),
        dataset_version=quotes_payload.get("dataset_version"),
    )
    response.status_code = response_status
    return response


@app.get(
    "/api/v1/map/layers/market-zones/{feature_id}/sheet",
    response_class=HTMLResponse,
    dependencies=[Depends(_require_private_template)],
)
async def get_omi_market_zone_details_sheet(request: Request, feature_id: int):
    """Render the selected OMI zone and its quote history for the map sheet."""
    if _theme_setup is None:
        raise HTTPException(status_code=503, detail="OMI map details require aecs4u-theme")

    source = get_map_layer_source()
    if not source.available:
        raise HTTPException(status_code=503, detail="Canonical PostGIS map source unavailable")
    try:
        details = await source.read_feature_details("market-zones", feature_id)
    except Exception as exc:
        logger.warning("OMI map detail lookup failed for feature %s: %s", feature_id, exc)
        raise HTTPException(status_code=503, detail="OMI zone details are temporarily unavailable") from exc
    if details is None:
        raise HTTPException(status_code=404, detail="OMI market zone not found")

    properties = details.get("properties") or {}
    comune = str(properties.get("codcom") or "").strip().upper()
    zona = str(properties.get("codzona") or "").strip().upper()
    if not comune or not zona:
        raise HTTPException(status_code=404, detail="OMI municipality or zone code is missing")

    try:
        quote_payload = await stats_service.aget_omi_zone_quote_history(comune, zona)
    except Exception as exc:
        logger.warning("OMI quote history lookup failed for %s/%s: %s", comune, zona, exc)
        quote_payload = {"quotes": [], "source": None, "dataset_version": None}

    quotes = quote_payload.get("quotes") or []
    quote_source = quote_payload.get("source")
    dataset_version = quote_payload.get("dataset_version")
    if not quotes:
        # Keep the sheet aligned with /omi/valuation, which uses the shared
        # theme quote table with aget_omi_quotes' latest published quote set.
        try:
            valuation_payload = await stats_service.aget_omi_quotes(comune, zona=zona)
            valuation_quotes = valuation_payload.get("quotes")
            if isinstance(valuation_quotes, list) and valuation_quotes:
                quotes = valuation_quotes
                quote_source = valuation_payload.get("source")
                dataset_version = valuation_payload.get("dataset_version")
        except Exception as exc:
            logger.warning("OMI valuation quote lookup failed for %s/%s: %s", comune, zona, exc)

    locale = detect_locale(request)
    gettext = make_gettext(locale)

    quote_groups = _omi_market_zone_quote_groups(quotes, gettext, locale)

    def gettext_with_values(message: str, **values: object) -> str:
        translated = gettext(message)
        return translated % values if values else translated

    template = _theme_setup.templates.env.get_template("partials/omi_market_zone_sheet.html")
    html = template.render(
        request=SimpleNamespace(state=SimpleNamespace(locale=locale)),
        _=gettext_with_values,
        locale=locale,
        properties=properties,
        quotes=quotes,
        quote_groups=quote_groups,
        source=quote_source,
        dataset_version=dataset_version,
    )
    return HTMLResponse(html)


def _omi_market_zone_quote_groups(quotes, gettext, locale: str) -> list[dict]:
    """Prepare property-type tabs and accessible history charts for one OMI zone."""
    groups: dict[str, dict] = {}
    for quote in quotes:
        code = str(quote.get("cod_tipologia") or quote.get("cod_tip_prev") or "").strip()
        name = str(
            quote.get("tipologia")
            or quote.get("descr_tipologia_en")
            or quote.get("descr_tip_prev")
            or ""
        ).strip()
        if code and code != "0":
            key = f"code:{code.casefold()}"
        elif name and name != "0":
            key = f"name:{name.casefold()}"
        else:
            key = "unknown"
        if key not in groups:
            label = name if name and name != "0" else code
            if not label or label == "0":
                label = gettext("Property type not specified")
            groups[key] = {"key": key, "label": label, "quotes": []}
        groups[key]["quotes"].append(quote)

    return [
        {
            **group,
            "charts": _omi_market_zone_quote_charts(group["quotes"], gettext, locale),
        }
        for group in groups.values()
    ]


def _omi_market_zone_quote_charts(quotes, gettext, locale: str) -> list[str]:
    """Render sale and rent ranges on their respective primary and secondary axes."""
    palette = ("#17798b", "#b54708", "#067647", "#6941c6", "#c11574", "#344054", "#1570ef", "#8a4b08")
    chart_title = gettext("Sale and rent ranges by period")

    def numeric(value):
        if value is None or isinstance(value, bool) or value == "":
            return None
        try:
            return stats_service._omi_postgres_number(value)
        except (TypeError, ValueError, OverflowError):
            return None

    def period_for(quote):
        year, semester = quote.get("anno"), quote.get("semestre")
        try:
            year, semester = int(year), int(semester)
        except (TypeError, ValueError):
            match = re.fullmatch(r"\s*(\d{4})\s*[-/]?\s*[Ss]?([12])\s*", str(quote.get("period") or ""))
            if not match:
                return None
            year, semester = int(match.group(1)), int(match.group(2))
        if year < 1900 or semester not in (1, 2):
            return None
        return (year, semester)

    def number_label(value, decimals):
        rendered = f"{value:,.{decimals}f}"
        if locale == "it":
            return rendered.replace(",", "§").replace(".", ",").replace("§", ".")
        return rendered

    state_rows: dict[str, dict[tuple[int, int], dict[str, tuple[float, float]]]] = {}
    for quote in quotes:
        period = period_for(quote)
        if period is None:
            continue
        state = str(quote.get("stato_conservazione") or "").strip() or gettext("Not specified")
        period_values = state_rows.setdefault(state, {}).setdefault(period, {})
        for metric, low_key, high_key in (
            ("sale", "prezzo_min", "prezzo_max"),
            ("rent", "locazione_min", "locazione_max"),
        ):
            low, high = numeric(quote.get(low_key)), numeric(quote.get(high_key))
            if low is not None and high is not None and 0 <= low <= high:
                period_values[metric] = (low, high)

    state_rows = {
        state: {period: values for period, values in rows.items() if values}
        for state, rows in state_rows.items()
        if any(rows.values())
    }
    periods = sorted({period for rows in state_rows.values() for period in rows})
    sale_ranges = [values["sale"] for rows in state_rows.values() for values in rows.values() if "sale" in values]
    rent_ranges = [values["rent"] for rows in state_rows.values() for values in rows.values() if "rent" in values]
    if not periods:
        has_values = any(
            numeric(quote.get(key)) is not None
            for quote in quotes
            for key in ("prezzo_min", "prezzo_max", "locazione_min", "locazione_max")
        )
        message = "Quotation period data are not available for this chart." if has_values else "No OMI quotation values are available for this chart."
        return [f'<p class="map-sheet-empty omi-zone-chart-empty">{html_lib.escape(gettext(message))}</p>']

    def value_scale(ranges):
        if not ranges:
            return 0.0, 1.0
        data_min = min(low for low, _ in ranges)
        data_max = max(high for _, high in ranges)
        spread = data_max - data_min
        margin = spread * 0.12 if spread else max(abs(data_max) * 0.12, 1.0)
        scale_min = max(0.0, data_min - margin)
        scale_max = data_max + margin
        return scale_min, scale_max if scale_max > scale_min else scale_min + 1.0

    sale_min, sale_max = value_scale(sale_ranges)
    rent_min, rent_max = value_scale(rent_ranges)
    width, height = 680, 270
    left, right, top, bottom = 78, 78, 18, 46
    plot_width, plot_height = width - left - right, height - top - bottom
    x_inset = min(12.0, plot_width / 4)

    def x_position(index):
        inner_width = plot_width - 2 * x_inset
        return left + x_inset + (inner_width / 2 if len(periods) == 1 else index * inner_width / (len(periods) - 1))

    def y_position(value, scale_min, scale_max):
        return top + (scale_max - value) * plot_height / (scale_max - scale_min)

    svg_parts = [
        f'<figure class="omi-zone-chart"><figcaption>{html_lib.escape(chart_title)}</figcaption>',
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{html_lib.escape(chart_title, quote=True)}">',
        f'<title>{html_lib.escape(chart_title)}</title>',
        f'<desc>{html_lib.escape(gettext("The primary axis shows sale price; the secondary axis shows rent."))}</desc>',
    ]
    for tick in range(5):
        ratio = tick / 4
        y = top + ratio * plot_height
        sale_value = sale_max - (sale_max - sale_min) * ratio
        rent_value = rent_max - (rent_max - rent_min) * ratio
        sale_tick = number_label(sale_value, 0) if sale_ranges else "—"
        rent_tick = number_label(rent_value, 2) if rent_ranges else "—"
        svg_parts.append(
            f'<g class="omi-zone-chart-grid"><line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" />'
            f'<text x="{left - 8}" y="{y + 4:.1f}" text-anchor="end">{sale_tick}</text>'
            f'<text x="{width - right + 8}" y="{y + 4:.1f}" text-anchor="start">{rent_tick}</text></g>'
        )
    svg_parts.append(
        f'<line class="omi-zone-chart-axis" x1="{left}" y1="{top}" x2="{left}" y2="{height - bottom}" />'
        f'<line class="omi-zone-chart-axis" x1="{width - right}" y1="{top}" x2="{width - right}" y2="{height - bottom}" />'
        f'<line class="omi-zone-chart-axis" x1="{left}" y1="{height - bottom}" x2="{width - right}" y2="{height - bottom}" />'
        f'<text class="omi-zone-chart-axis-label" transform="translate(8 {top + plot_height / 2:.1f}) rotate(-90)" text-anchor="middle">{html_lib.escape(gettext("Sale price (€/m²)"))}</text>'
        f'<text class="omi-zone-chart-axis-label" transform="translate({width - 8} {top + plot_height / 2:.1f}) rotate(90)" text-anchor="middle">{html_lib.escape(gettext("Rent (€/m² per month)"))}</text>'
    )
    label_step = max(1, (len(periods) - 1 + 7) // 8)
    for index, (year, semester) in enumerate(periods):
        if index and index != len(periods) - 1 and index % label_step:
            continue
        svg_parts.append(
            f'<text class="omi-zone-chart-period" x="{x_position(index):.1f}" y="{height - 12}" text-anchor="middle">{year} S{semester}</text>'
        )

    states = list(state_rows)
    series_count = max(1, len(states) * 2)
    series_spacing = min(10.0, 20.0 / series_count)
    metric_specs = (("sale", sale_min, sale_max, 0), ("rent", rent_min, rent_max, 2))
    for state_index, state in enumerate(states):
        color = palette[state_index % len(palette)]
        rows = state_rows[state]
        for metric_index, (metric, scale_min, scale_max, decimals) in enumerate(metric_specs):
            if not any(metric in values for values in rows.values()):
                continue
            offset_index = state_index * 2 + metric_index
            offset = (offset_index - (series_count - 1) / 2) * series_spacing
            midpoint_points, marks = [], []
            for period_index, period in enumerate(periods):
                values = rows.get(period, {})
                if metric not in values:
                    continue
                low, high = values[metric]
                x = x_position(period_index) + offset
                y_low = y_position(low, scale_min, scale_max)
                y_high = y_position(high, scale_min, scale_max)
                y_mid = y_position((low + high) / 2, scale_min, scale_max)
                midpoint_points.append((period_index, x, y_mid))
                period_text = f"{period[0]} S{period[1]}"
                metric_label = gettext("Sale price (€/m²)") if metric == "sale" else gettext("Rent (€/m² per month)")
                tooltip = f"{period_text} · {state} · {metric_label}: {number_label(low, decimals)}–{number_label(high, decimals)}"
                mark = (
                    f'<g class="omi-zone-chart-range omi-zone-chart-{metric}"><title>{html_lib.escape(tooltip)}</title>'
                    f'<line x1="{x:.1f}" y1="{y_high:.1f}" x2="{x:.1f}" y2="{y_low:.1f}" />'
                    f'<line x1="{x - 3:.1f}" y1="{y_high:.1f}" x2="{x + 3:.1f}" y2="{y_high:.1f}" />'
                    f'<line x1="{x - 3:.1f}" y1="{y_low:.1f}" x2="{x + 3:.1f}" y2="{y_low:.1f}" />'
                )
                marker = (
                    f'<circle cx="{x:.1f}" cy="{y_mid:.1f}" r="3.1" />'
                    if metric == "sale"
                    else f'<rect x="{x - 2.6:.1f}" y="{y_mid - 2.6:.1f}" width="5.2" height="5.2" />'
                )
                marks.append(mark + marker + "</g>")
            path_segments, previous_index = [], None
            for period_index, x, y in midpoint_points:
                command = "L" if previous_index is not None and period_index == previous_index + 1 else "M"
                path_segments.append(f"{command}{x:.1f},{y:.1f}")
                previous_index = period_index
            path_data = " ".join(path_segments)
            marks_html = "".join(marks)
            svg_parts.append(
                f'<g class="omi-zone-chart-series omi-zone-chart-{metric}" style="--series-color:{color}">'
                f'<title>{html_lib.escape(state)} · {html_lib.escape(metric_label)}</title>'
                f'<path d="{path_data}" />{marks_html}</g>'
            )

    svg_parts.append("</svg><ul class=\"omi-zone-chart-legend omi-zone-chart-state-legend\">")
    for state_index, state in enumerate(states):
        color = palette[state_index % len(palette)]
        svg_parts.append(
            f'<li style="--series-color:{color}"><span aria-hidden="true"></span>{html_lib.escape(state)}</li>'
        )
    svg_parts.append("</ul><ul class=\"omi-zone-chart-legend omi-zone-chart-metric-legend\">")
    if sale_ranges:
        svg_parts.append(
            f'<li><span class="omi-zone-chart-sale-key" aria-hidden="true"></span>{html_lib.escape(gettext("Sale price (€/m²)"))}</li>'
        )
    if rent_ranges:
        svg_parts.append(
            f'<li><span class="omi-zone-chart-rent-key" aria-hidden="true"></span>{html_lib.escape(gettext("Rent (€/m² per month)"))}</li>'
        )
    svg_parts.append("</ul></figure>")
    return ["".join(svg_parts)]


_ACCOUNT_LOCALES = (("it", "Italiano"), ("en", "English"))


def _account_nav_items(gettext) -> list[dict]:
    return [
        {
            "id": "land-registry",
            "label": gettext("Land Registry"),
            "icon": "fa-map",
            "children": [
                {"label": gettext("Cadastral map"), "url": "/map", "icon": "fa-map-marked-alt"},
            ],
        },
        {
            "id": "account",
            "label": gettext("Account"),
            "icon": "fa-user",
            "children": [
                {"label": gettext("Profile"), "url": "/profile", "icon": "fa-id-card"},
                {"label": gettext("Settings"), "url": "/settings", "icon": "fa-sliders-h"},
            ],
        },
    ]


async def _render_account_page(request: Request, user, template_name: str, title: str, **context):
    """Render an aecs4u-theme account template, sending signed-out visitors to login."""
    if user is None:
        return RedirectResponse(url=f"/auth/login?next={request.url.path}", status_code=302)
    if _theme_setup is None:
        raise HTTPException(status_code=503, detail="Account pages require aecs4u-theme")
    locale = detect_locale(request)
    request.state.locale = locale
    gettext = make_gettext(locale)
    return _theme_setup.render(
        template_name,
        request,
        user=user,
        sidebar_enabled=_sidebar_enabled(user),
        _=gettext,
        locale=locale,
        page_lang=locale,
        site_name="Land Registry",
        page_title=gettext(title),
        nav_items=_account_nav_items(gettext),
        **context,
    )


@app.get("/profile", response_class=HTMLResponse, dependencies=[Depends(_require_private_template)])
async def account_profile(request: Request, user=Depends(get_current_user_optional)):
    """Account identity plus a summary of the user's parcel shortlist."""
    workspace = await account_workspace_snapshot(user.id) if user else {}
    return await _render_account_page(
        request, user, "land_registry/profile.html", "Profile", workspace=workspace,
    )


@app.get("/settings", response_class=HTMLResponse, dependencies=[Depends(_require_private_template)])
async def account_settings(request: Request, user=Depends(get_current_user_optional)):
    """Language, map defaults, privacy and sign-in settings."""
    preferences = await load_account_preferences(user.id) if user else None
    # Admin boundaries are managed automatically below the parcel zoom
    # threshold, so offering them as opening defaults would fight that logic.
    layers = [
        layer for layer in map_layer_catalog()
        if layer["id"] != "raster-coverage" and layer.get("role") != "admin-substitute"
    ]
    return await _render_account_page(
        request,
        user,
        "land_registry/settings.html",
        "Settings",
        preferences=(preferences or UserPreferences()).model_dump(),
        preferences_available=preferences is not None,
        api_key_max_active=public_api_settings.max_active_keys,
        api_key_requests_per_hour=public_api_settings.requests_per_hour,
        map_layers=layers,
        supported_locales=_ACCOUNT_LOCALES,
        current_locale=detect_locale(request),
    )


def _make_info_page(key: str):
    async def info_page(request: Request):
        locale = detect_locale(request)
        gettext = make_gettext(locale)
        context = {
            "_": gettext,
            "locale": locale,
            "page_lang": locale,
            "public_base_url": public_base_url(request),
            **build_page(key, gettext),
        }
        return templates.TemplateResponse(request, "legal.html", context)

    info_page.__name__ = f"info_page_{key}"
    return info_page


# The footer, cookie banner and header link to these; they used to 404.
for _page_key in PAGE_KEYS:
    _page_dependencies = [] if _page_key in {"privacy", "terms", "help", "contact"} else [Depends(_require_private_template)]
    app.add_api_route(
        f"/{_page_key}",
        _make_info_page(_page_key),
        methods=["GET"],
        response_class=HTMLResponse,
        include_in_schema=False,
        dependencies=_page_dependencies,
    )


@app.get("/notifications", response_class=HTMLResponse, dependencies=[Depends(_require_private_template)])
async def notifications_page(request: Request, user=Depends(get_current_user_optional)):
    """Show notifications belonging to the signed-in user."""
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    from land_registry.routers.notifications import _db, _row

    try:
        db = _db()
    except HTTPException as exc:
        if exc.status_code != 503:
            raise
        db = None
    rows = [] if db is None else await db.fetch(
        """SELECT notification.id, notification.title, notification.message,
                  notification.priority, notification.is_read,
                  notification.action_url, notification.action_label,
                  notification.extra_data, notification.created_at,
                  event.status AS alert_status, event.resolved_at
           FROM notifications AS notification
           LEFT JOIN parcel_hazard_alert_events AS event
             ON event.notification_id = notification.id
           WHERE notification.user_id = $1 AND notification.is_archived = FALSE
             AND NOT EXISTS (
                 SELECT 1 FROM parcel_hazard_alert_events AS alert
                 WHERE alert.notification_id = notification.id
                   AND alert.status = 'resolved'
                   AND alert.resolved_at <= CURRENT_TIMESTAMP - INTERVAL '90 days'
             )
           ORDER BY notification.created_at DESC, notification.id DESC LIMIT 100""",
        str(user.id),
    )
    locale = detect_locale(request)
    english = locale.startswith("en")
    title = "Notifications" if english else "Notifiche"
    if db is None:
        # An unreadable store must not look like an empty inbox.
        empty = (
            "Notifications are not available on this server."
            if english else "Le notifiche non sono disponibili su questo server."
        )
    else:
        empty = "No notifications yet." if english else "Non ci sono ancora notifiche."
    mark_read = "Mark as read" if english else "Segna come letta"
    resolve_label = "Resolve alert" if english else "Risolvi avviso"
    resolved_label = "Resolved" if english else "Risolto"
    cards = []
    for raw in rows:
        item = _row(raw)
        extra = item.get("extra_data") or {}
        extra = extra if isinstance(extra, dict) else {}
        parcel = html_lib.escape(str(extra.get("parcel_reference") or ""))
        source = html_lib.escape(str(extra.get("source") or ""))
        target = item.get("action_url")
        internal_target = str(target or "")
        action = (
            f'<a href="{html_lib.escape(internal_target, quote=True)}">{html_lib.escape(str(item.get("action_label") or ("Open" if english else "Apri")))}</a>'
            if internal_target.startswith("/") and not internal_target.startswith("//") else ""
        )
        source_url = extra.get("source_record_url")
        try:
            source_parts = urlsplit(str(source_url or ""))
            valid_source_url = source_parts.scheme == "https" and bool(source_parts.hostname) and not source_parts.username
        except ValueError:
            valid_source_url = False
        source_action = (
            f'<a href="{html_lib.escape(str(source_url), quote=True)}" target="_blank" rel="noopener noreferrer">'
            f'{"Source record" if english else "Scheda della fonte"}</a>'
            if valid_source_url else ""
        )
        read_status = "" if item.get("is_read") else f'<button type="button" data-read-id="{int(item["id"])}">{mark_read}</button>'
        is_parcel_alert = extra.get("kind") == "parcel_hazard_alert"
        alert_status = item.get("alert_status")
        resolve_action = (
            f'<button type="button" data-resolve-id="{int(item["id"])}">{resolve_label}</button>'
            if is_parcel_alert and alert_status == "active"
            else f'<span class="notification-resolved">{resolved_label}</span>'
            if is_parcel_alert and alert_status == "resolved" else ""
        )
        created = html_lib.escape(str(item.get("created_at") or ""))
        cards.append(
            f'<article class="notification-card" data-notification-id="{int(item["id"])}" data-read="{str(bool(item.get("is_read"))).lower()}">'
            f'<h2>{html_lib.escape(str(item.get("title") or ""))}</h2>'
            f'<p>{html_lib.escape(str(item.get("message") or ""))}</p>'
            f'<small>{created}{f" · {parcel}" if parcel else ""}{f" · {source}" if source else ""}</small>'
            f'<p>{action} {source_action} <span class="notification-read-status">{read_status} {resolve_action}</span></p></article>'
        )
    body = "".join(cards) or f'<p class="empty">{empty}</p>'
    nonce = html_lib.escape(str(getattr(request.state, "csp_nonce", "")), quote=True)
    script = (
        '<script nonce="' + nonce + '">document.addEventListener("click",async(event)=>{'
        'const resolve=event.target.closest("[data-resolve-id]");if(resolve){resolve.disabled=true;'
        'try{const response=await fetch("/api/v1/notifications/"+encodeURIComponent(resolve.dataset.resolveId)+"/resolve",'
        '{method:"PATCH",headers:{Accept:"application/json"}});if(!response.ok)throw new Error();'
        'const card=resolve.closest(".notification-card");if(card)card.dataset.resolved="true";'
        'const readButton=card&&card.querySelector("[data-read-id]");if(readButton)readButton.remove();'
        'resolve.replaceWith(document.createTextNode("' + resolved_label + '"));'
        '}catch(_error){resolve.disabled=false;resolve.textContent="' + ("Could not resolve alert" if english else "Impossibile risolvere l'avviso") + '";}return;}'
        'const button=event.target.closest("[data-read-id]");if(!button)return;'
        'button.disabled=true;try{const response=await fetch("/api/v1/notifications/"+encodeURIComponent(button.dataset.readId)+"/read",'
        '{method:"PATCH",headers:{Accept:"application/json"}});if(!response.ok)throw new Error();'
        'const card=button.closest(".notification-card");if(card)card.dataset.read="true";button.remove();'
        '}catch(_error){button.disabled=false;button.textContent="' + ("Could not mark as read" if english else "Impossibile segnare come letta") + '";}'
        '});</script>'
    )
    return HTMLResponse(
        "<!doctype html><html lang=\"" + locale + "\"><head><meta charset=\"utf-8\">"
        + "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        + f"<title>{title} · Land Registry</title>"
        + "<style>body{font:16px/1.6 system-ui;margin:0;background:#f7f8fa;color:#1d2733}main{max-width:760px;margin:32px auto;padding:16px}article{background:white;border:1px solid #dde2e8;border-radius:10px;padding:12px 18px;margin:12px 0}article[data-read=false]{border-left:4px solid #1a5490}small{color:#5a6877}a,button{color:#1a5490}button{cursor:pointer}</style>"
        + "</head><body><main><p><a href=\"/map\">← Land Registry</a></p>"
        + f"<h1>{title}</h1>{body}</main>{script}</body></html>"
    )


@app.get("/documents/{type}", response_class=HTMLResponse)
async def document_type_landing_page(type: str, request: Request):
    """Explain one generated parcel document and the inputs it needs."""
    from land_registry.documents.registry import get_document_type

    spec = get_document_type(type)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown parcel document type")
    locale = detect_locale(request)
    payload = spec.as_dict(locale)
    title = html_lib.escape(str(payload["title"]))
    purpose = html_lib.escape(str(payload["purpose"]))
    limits = html_lib.escape(str(payload["limits"]))
    availability_reason = html_lib.escape(str(payload.get("availability_reason") or ""))
    audience = html_lib.escape(str(payload["audience"]))
    page_range = html_lib.escape(str(payload["page_range"]))
    availability_label = make_gettext(locale)("Not available yet")
    required = payload["required_inputs"]
    labels = {
        "it": ("Documento particella", "Dati richiesti", "Apri la mappa", "Limiti d'uso", "Destinatari", "Lunghezza indicativa", "PDF di esempio", "Anteprima non disponibile: non è presente una particella di esempio verificata e riproducibile.", "Anteprima non disponibile finché questo tipo di documento resta bloccato."),
        "en": ("Parcel document", "Required inputs", "Open the map", "Limits", "Intended audience", "Indicative length", "Sample PDF", "Preview unavailable: no verified, reproducible sample parcel is registered.", "Preview unavailable while this document type is gated."),
    }["en" if locale.startswith("en") else "it"]
    availability_notice = (
        f"<p role=\"status\"><strong>{html_lib.escape(availability_label)}:</strong> {availability_reason}</p>"
        if payload.get("available") is False and availability_reason else ""
    )
    inputs_html = "".join(f"<li>{html_lib.escape(str(item))}</li>" for item in required)
    html = (
        "<!doctype html><html lang=\"" + locale + "\"><head><meta charset=\"utf-8\">"
        + "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        + f"<title>{title} · Land Registry</title>"
        + "<style>body{font:16px/1.6 system-ui;margin:0;background:#f7f8fa;color:#1d2733}"
        + "main{max-width:760px;margin:48px auto;padding:24px;background:white;border:1px solid #dde2e8;border-radius:12px}"
        + "a{color:#1a5490}</style></head><body><main>"
        + f"<p>{html_lib.escape(labels[0])}</p><h1>{title}</h1><p>{purpose}</p>"
        + availability_notice
        + f"<p><strong>{html_lib.escape(labels[4])}:</strong> {audience}</p>"
        + f"<p><strong>{html_lib.escape(labels[5])}:</strong> {page_range}</p>"
        + f"<h2>{html_lib.escape(labels[3])}</h2><p>{limits}</p>"
        + (f"<h2>{html_lib.escape(labels[1])}</h2><ul>{inputs_html}</ul>" if required else "")
        + f"<h2>{html_lib.escape(labels[6])}</h2><p>{html_lib.escape(labels[8] if payload.get('available') is False else labels[7])}</p>"
        + f"<p><a href=\"/map\">{html_lib.escape(labels[2])}</a></p></main></body></html>"
    )
    return HTMLResponse(html)


@app.get("/data-sources", response_class=HTMLResponse)
async def data_sources_page(request: Request):
    """Publish provider attribution plus parcel-API field methodology and freshness."""
    locale = detect_locale(request)
    request.state.locale = locale
    gettext = make_gettext(locale)
    basis_labels = {
        "official_terms_reviewed": gettext("Official provider terms reviewed"),
        "official_api_documentation_reviewed": gettext("Official API documentation and licence reviewed"),
        "official_methodology_reviewed": gettext("Official provider methodology reviewed"),
        "official_general_policy_reviewed": gettext("Official general data policy reviewed; product licence pending"),
        "official_policy_scope_reviewed": gettext("Official policy scope reviewed; product-specific terms pending"),
        "official_reuse_policy_reviewed": gettext("Official reuse policy reviewed; no licence name asserted"),
        "official_service_access_reviewed": gettext("Official service access reviewed; data reuse terms pending"),
        "official_provider_terms_reviewed_no_data_license_asserted": gettext(
            "Official provider terms reviewed; no data licence asserted"
        ),
        "official_data_use_policy_reviewed": gettext(
            "Official data-use policy reviewed; no separate licence asserted"
        ),
        "official_public_access_reviewed": gettext("Official public-access guide reviewed; reuse licence not stated"),
        "provider_product_page_reviewed": gettext("Provider product page reviewed"),
        "provider_public_guide_open_license_name_unverified": gettext(
            "Provider guide states an open licence; the named licence is unverified"
        ),
        "upstream_contract_review_pending": gettext("Upstream package contract; provider terms review pending"),
        "adapter_declaration_review_pending": gettext("Adapter declaration; official provider terms review pending"),
        "citation_verified_license_pending": gettext("Provider citation verified; licence review pending"),
        "provider_terms_review_pending": gettext("Provider terms review pending"),
    }
    sources = [
        {
            "entry": entry,
            "review_status": basis_labels.get(entry.license_basis, gettext("Provider terms review pending")),
        }
        for entry in SOURCE_CATALOG
    ]
    source_entries = {entry.key: entry for entry in SOURCE_CATALOG}
    parcel_fields = [
        {
            "entry": field,
            "fields": gettext(field.fields),
            "provider_note": gettext(field.provider_note) if field.provider_note else "",
            "method_scope": gettext(field.method_scope),
            "version_freshness": gettext(field.version_freshness),
            "sources": [
                source_entries[key]
                for key in field.source_keys
                if key in source_entries
            ],
        }
        for field in PARCEL_API_FIELD_CATALOG
    ]
    context = {
        "_": gettext,
        "locale": locale,
        "page_lang": locale,
        "sources": sources,
        "parcel_fields": parcel_fields,
        "page_title": gettext("Data sources and reuse"),
        "public_base_url": public_base_url(request),
    }
    return templates.TemplateResponse(request, "data_sources.html", context)


@app.get("/map_table", dependencies=[Depends(_require_private_template)])
async def show_map_table(request: Request):
    """
    Display map table using Panel.
    Uses configured Panel route from settings (currently points to main dashboard).
    """
    try:
        if not await _panel_embed_available():
            raise RuntimeError("Panel is unavailable or not browser-accessible")
        tabulator = await asyncio.to_thread(_panel_server_document, PANEL_MAP_TABLE_URL)
    except Exception as exc:
        logger.warning("Panel map table could not be embedded: %s", exc)
        tabulator = ""
    return templates.TemplateResponse(request, "tabulator.html", {
        "tabulator": tabulator,
        "title": f"{contextvar_gettext('Map Table')} · {contextvar_gettext('Land Registry')}",
        "page_description": contextvar_gettext("Explore cadastral parcels in an interactive attribute table."),
        "replacement_url": "/map?panel=table&notice=table",
        "replacement_label": contextvar_gettext("Open the map attribute table"),
        "fallback_message": contextvar_gettext("The table service did not connect. The map now has a built-in attribute table."),
    })


@app.get("/adjacency_table", dependencies=[Depends(_require_private_template)])
async def show_adjacency_table(request: Request):
    """
    Display adjacency analysis table using Panel.
    Uses configured Panel route from settings (currently points to main dashboard).
    """
    try:
        if not await _panel_embed_available():
            raise RuntimeError("Panel is unavailable or not browser-accessible")
        tabulator = await asyncio.to_thread(_panel_server_document, PANEL_ADJACENCY_TABLE_URL)
    except Exception as exc:
        logger.warning("Panel adjacency table could not be embedded: %s", exc)
        tabulator = ""
    return templates.TemplateResponse(request, "tabulator.html", {
        "tabulator": tabulator,
        "title": f"{contextvar_gettext('Adjacency Table')} · {contextvar_gettext('Land Registry')}",
        "page_description": contextvar_gettext("Review parcels adjacent to the selected cadastral parcel."),
        "replacement_url": "/map?notice=adjacency",
        "replacement_label": contextvar_gettext("Open cadastral map"),
        "fallback_message": contextvar_gettext("Select a parcel to find adjacent parcels from its details panel."),
    })


@app.get("/mapping_table", dependencies=[Depends(_require_private_template)])
async def show_mapping_table(request: Request):
    """
    Display mapping/drawing table using Panel.
    Uses configured Panel route from settings (currently points to main dashboard).
    """
    try:
        if not await _panel_embed_available():
            raise RuntimeError("Panel is unavailable or not browser-accessible")
        tabulator = await asyncio.to_thread(_panel_server_document, PANEL_MAPPING_TABLE_URL)
    except Exception as exc:
        logger.warning("Panel mapping table could not be embedded: %s", exc)
        tabulator = ""
    return templates.TemplateResponse(request, "tabulator.html", {
        "tabulator": tabulator,
        "title": f"{contextvar_gettext('Mapping Table')} · {contextvar_gettext('Land Registry')}",
        "page_description": contextvar_gettext("Use drawing and zoning tools with cadastral map data."),
        "replacement_url": "/map?panel=table",
        "replacement_label": contextvar_gettext("Open drawing and zone tools"),
        "fallback_message": contextvar_gettext("The mapping table is part of the file and drawing workspace."),
    })


@app.get("/", response_class=HTMLResponse)
async def redirect_root_to_map():
    """Redirect root to canonical map shell."""
    return RedirectResponse(url="/map", status_code=307)


@app.exception_handler(404)
async def not_found_handler(request: Request, exc: Exception):
    """Render a public branded 404 for browser navigation and JSON for APIs."""
    detail = getattr(exc, "detail", "Not Found")
    wants_html = "text/html" in request.headers.get("accept", "")
    if wants_html and not request.url.path.startswith(("/api", "/static", "/docs", "/redoc", "/openapi")):
        locale = detect_locale(request)
        return templates.TemplateResponse(
            request,
            "not_found.html",
            {"_": make_gettext(locale), "locale": locale, "page_lang": locale},
            status_code=404,
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse({"detail": detail}, status_code=404)


def _wants_branded_error_page(request: Request) -> bool:
    return (
        "text/html" in request.headers.get("accept", "")
        and not request.url.path.startswith(("/api", "/static", "/docs", "/redoc", "/openapi"))
    )


async def _branded_server_error(request: Request, status_code: int):
    locale = detect_locale(request)
    gettext = make_gettext(locale)
    message = gettext("The service is temporarily unavailable. Please try again.") if status_code == 503 else gettext(
        "Something went wrong. Please try again."
    )
    return templates.TemplateResponse(
        request,
        "server_error.html",
        {
            "_": gettext,
            "locale": locale,
            "page_lang": locale,
            "status_code": status_code,
            "error_message": message,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code in {500, 503}:
        if _wants_branded_error_page(request):
            return await _branded_server_error(request, exc.status_code)
        detail = "Service temporarily unavailable" if exc.status_code == 503 else "Internal server error"
        return JSONResponse({"detail": detail}, status_code=exc.status_code, headers=exc.headers)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.exception("unhandled_request_error", extra={"path": request.url.path})
    if _wants_branded_error_page(request):
        return await _branded_server_error(request, 500)
    return JSONResponse({"detail": "Internal server error"}, status_code=500)


@app.get("/landing", response_class=HTMLResponse)
async def landing_page(request: Request):
    """Static product overview.

    It used to show cadastral file counts, which meant a full scan of the local
    cadastral directory on a cold cache (26 s) and zeros where that tree is not
    mounted. The page now carries no live statistics.
    """
    locale = detect_locale(request)
    return templates.TemplateResponse(request, "landing.html", {
        "_": make_gettext(locale),
        "locale": locale,
        "public_base_url": public_base_url(request),
        "app_name": app_settings.app_name,
        "app_version": app_settings.app_version,
    })


@app.get("/cadastral-data", response_class=HTMLResponse, dependencies=[Depends(_require_private_template)])
async def show_cadastral_data(request: Request):
    """Display the Italian cadastral data structure in a readable HTML format"""
    try:
        # Load cadastral data using utility (offloaded — see /map route comment)
        cadastral = await asyncio.to_thread(load_cadastral_structure)
        if not cadastral:
            locale = detect_locale(request)
            return templates.TemplateResponse(
                request,
                "cadastral_data_unavailable.html",
                {"_": make_gettext(locale), "locale": locale, "page_lang": locale},
                status_code=503,
            )

        cadastral_data = cadastral.data
        stats = cadastral.stats

        # Load municipality flags data
        municipality_flags = {}
        try:
            flags_paths = [
                os.path.join(root_folder, "../data/municipality_flags.json"),
                "/app/data/municipality_flags.json",
                os.path.join(os.getcwd(), "data/municipality_flags.json"),
            ]

            for path in flags_paths:
                if os.path.exists(path):
                    with open(path, 'r', encoding='utf-8') as f:
                        municipality_flags = json.load(f)
                    logger.info(f"Loaded municipality flags from {path}")
                    break
        except Exception as e:
            logger.warning(f"Could not load municipality flags: {e}")

        # Calculate file availability from SQLite cache
        available_files = 0
        missing_files = 0
        uncached_files = 0

        try:
            # Collect all file paths
            all_file_paths = []
            for region_name, region_data in cadastral_data.items():
                for province_code, province_data in region_data.items():
                    for municipality_key, municipality_data in province_data.items():
                        if isinstance(municipality_data, dict):
                            files = municipality_data.get('files', [])
                            # Collect S3 keys for cache lookup
                            for file_name in files:
                                s3_key = f"ITALIA/{region_name}/{province_code}/{municipality_key}/{file_name}"
                                all_file_paths.append(s3_key)

            # Get cached file availability status
            cached_statuses = file_availability_db.get_file_status_batch(
                all_file_paths,
                max_age_hours=24
            )

            # Count available and missing files from cache
            for s3_key in all_file_paths:
                if s3_key in cached_statuses:
                    status_code = cached_statuses[s3_key]
                    if status_code == 200:
                        available_files += 1
                    elif status_code == 404:
                        missing_files += 1
                    # Other status codes (errors) are not counted as available or missing

            # Files not in cache are considered unknown
            uncached_files = len(all_file_paths) - len(cached_statuses)

        except Exception as cache_error:
            logger.error(f"Could not access file availability cache: {cache_error}", exc_info=True)

        # Render template with cadastral data and flags
        locale = detect_locale(request)
        gt = make_gettext(locale)
        return templates.TemplateResponse(request, "cadastral_data.html", {
            "_": gt,
            "locale": locale,
            # cadastral_data.js rebuilds the stats line client-side after
            # filtering — window._i18n lets it use the same translations as
            # the server-rendered version instead of hardcoded English.
            "i18n_strings": {
                "Statistics:": gt("Statistics:"),
                "Regions": gt("Regions"),
                "Provinces": gt("Provinces"),
                "Municipalities": gt("Municipalities"),
                "Files": gt("Files"),
            },
            "cadastral_data": cadastral_data,
            "municipality_flags": municipality_flags,
            "total_regions": stats['total_regions'],
            "total_provinces": stats['total_provinces'],
            "total_municipalities": stats['total_municipalities'],
            "total_files": stats['total_files'],
            "available_files": available_files,
            "missing_files": missing_files,
            "uncached_files": uncached_files,
            "clerk_publishable_key": get_auth_config().clerk_publishable_key,
        })

    except json.JSONDecodeError as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error parsing cadastral structure file: {str(e)}"
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error reading cadastral structure: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Error reading cadastral structure: {str(e)}"
        )


@app.get("/api/v1/table-data", response_model=TableDataResponse)
async def get_table_data(
    page: int = 1,
    size: int = 100,
    search: Optional[str] = None,
    sort_field: Optional[str] = None,
    sort_dir: Optional[str] = "asc",
    filter_field: Optional[str] = None,
    filter_value: Optional[str] = None
):
    """Get paginated table data for the current GeoDataFrame with server-side filtering and sorting."""
    def _query(df: pd.DataFrame) -> dict:
        if df is None or len(df) == 0:
            return {"data": [], "total": 0, "page": page, "size": size,
                    "total_pages": 0, "columns": []}

        # Preserve original GeoDataFrame row index so the frontend can look up geometry
        df = df.reset_index(drop=True).copy()
        df["__idx__"] = df.index

        con = duckdb.connect()
        con.register("parcels", df)

        # --- build WHERE clause -------------------------------------------------
        conditions: list[str] = []
        params: list = []

        if filter_field and filter_value:
            # Quote identifier; reject names that contain double-quotes to avoid injection
            if '"' not in filter_field and filter_field in df.columns:
                conditions.append(f'LOWER(CAST("{filter_field}" AS VARCHAR)) LIKE ?')
                params.append(f"%{filter_value.lower()}%")

        if search:
            col_conditions = [
                f'LOWER(CAST("{c}" AS VARCHAR)) LIKE ?'
                for c in df.columns
                if '"' not in c
            ]
            if col_conditions:
                conditions.append(f"({' OR '.join(col_conditions)})")
                params.extend([f"%{search.lower()}%"] * len(col_conditions))

        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""

        # --- count total matching rows -----------------------------------------
        total = con.execute(
            f"SELECT COUNT(*) FROM parcels {where_sql}", params
        ).fetchone()[0]

        if total == 0:
            return {"data": [], "total": 0, "page": page, "size": size,
                    "total_pages": 0, "columns": list(df.columns)}

        # --- ORDER BY -----------------------------------------------------------
        order_sql = ""
        if sort_field and '"' not in sort_field and sort_field in df.columns:
            direction = "DESC" if (sort_dir or "asc").lower() == "desc" else "ASC"
            order_sql = f'ORDER BY "{sort_field}" {direction}'

        # --- paginated fetch ----------------------------------------------------
        offset = (page - 1) * size
        result = con.execute(
            f"SELECT * FROM parcels {where_sql} {order_sql} LIMIT ? OFFSET ?",
            params + [size, offset],
        ).fetchdf()

        total_pages = (total + size - 1) // size
        records = result.to_dict("records")
        return {
            "data": records,
            "total": total,
            "page": page,
            "size": size,
            "total_pages": total_pages,
            "columns": [c for c in df.columns if c != "__idx__"],
            "filtered_total": total,
        }

    try:
        df = await asyncio.to_thread(_map_state.get_display_df)
        return await asyncio.to_thread(_query, df)
    except Exception as e:
        logger.error(f"Error fetching table data: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error fetching table data: {str(e)}")


@app.get(
    "/api/v1/adjacency-data",
    response_model=TableDataResponse,
    responses={503: {"model": ServiceUnavailableResponse}}
)
async def get_adjacency_data(
    page: int = 1,
    size: int = 100,
    search: Optional[str] = None,
    sort_field: Optional[str] = None,
    sort_dir: Optional[str] = "asc",
    filter_field: Optional[str] = None,
    filter_value: Optional[str] = None
):
    """
    Get paginated adjacency analysis data with server-side filtering and sorting.

    NOTE: This feature is currently not implemented.
    """
    # Adjacency analysis feature is not yet implemented
    logger.info("Adjacency data endpoint called - feature not implemented")
    raise HTTPException(
        status_code=503,
        detail="Adjacency analysis feature is not yet implemented. This endpoint will be available in a future release.",
        headers={"Retry-After": ""}
    )


@app.get(
    "/api/v1/mapping-data",
    response_model=TableDataResponse,
    responses={503: {"model": ServiceUnavailableResponse}}
)
async def get_mapping_data(
    page: int = 1,
    size: int = 100,
    search: Optional[str] = None,
    sort_field: Optional[str] = None,
    sort_dir: Optional[str] = "asc",
    filter_field: Optional[str] = None,
    filter_value: Optional[str] = None
):
    """
    Get paginated mapping/drawing data with server-side filtering and sorting.

    NOTE: This feature is currently not implemented.
    """
    # Mapping/drawing data storage feature is not yet implemented
    logger.info("Mapping data endpoint called - feature not implemented")
    raise HTTPException(
        status_code=503,
        detail="Mapping/drawing data storage feature is not yet implemented. This endpoint will be available in a future release.",
        headers={"Retry-After": ""}
    )
