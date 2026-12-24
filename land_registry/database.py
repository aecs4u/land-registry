"""
Database module for Neon PostgreSQL integration.

Provides connection management and query utilities for the land registry app.
Uses Neon serverless PostgreSQL for persistent storage of:
- User data and preferences
- Saved map configurations
- Cadastral query history
- Application metadata

The canonical shared SQLModel/Alembic definitions belong to ``aecs4u-domain``.
The DDL in this module is the existing application-store compatibility
initializer; it is not a replacement domain model layer.
"""

import asyncio
import logging
import json
from contextlib import asynccontextmanager, contextmanager
from typing import Optional, Any, AsyncGenerator, Generator
from urllib.parse import urlparse
from uuid import UUID

from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)


class DatabaseSettings(BaseSettings):
    """Database configuration settings for Neon PostgreSQL."""

    # Neon PostgreSQL connection string
    # Format: postgresql://user:password@host/database?sslmode=require
    database_url: Optional[str] = None

    # Alternative: individual connection parameters
    db_host: Optional[str] = None
    db_port: int = 5432
    db_name: str = "land_registry"
    db_user: Optional[str] = None
    db_password: Optional[str] = None
    db_sslmode: str = "require"  # Neon requires SSL

    # Connection pool settings
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout: int = 30
    db_pool_recycle: int = 1800  # Recycle connections after 30 minutes

    # Query settings
    db_echo: bool = False  # Log SQL queries (useful for debugging)
    db_statement_timeout: int = 30000  # 30 seconds in milliseconds

    class Config:
        env_prefix = ""  # Use standard env var names
        case_sensitive = False
        extra = "ignore"

    def get_connection_url(self) -> Optional[str]:
        """Build the database connection URL."""
        # Prefer DATABASE_URL if set
        if self.database_url:
            return self.database_url

        # Build from individual parameters
        if self.db_host and self.db_user and self.db_password:
            return (
                f"postgresql://{self.db_user}:{self.db_password}"
                f"@{self.db_host}:{self.db_port}/{self.db_name}"
                f"?sslmode={self.db_sslmode}"
            )

        return None

    def get_async_connection_url(self) -> Optional[str]:
        """Build the async database connection URL (for asyncpg)."""
        url = self.get_connection_url()
        if url:
            # Replace postgresql:// with postgresql+asyncpg://
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        return None


# Global settings instance
db_settings = DatabaseSettings()


# Lazy imports for database libraries
_psycopg2 = None
_asyncpg = None
_sqlalchemy = None


def _get_psycopg2():
    """Lazy import of psycopg2."""
    global _psycopg2
    if _psycopg2 is None:
        try:
            import psycopg2
            import psycopg2.pool
            _psycopg2 = psycopg2
        except ImportError:
            logger.warning("psycopg2 not installed. Install with: pip install psycopg2-binary")
            raise
    return _psycopg2


def _get_asyncpg():
    """Lazy import of asyncpg."""
    global _asyncpg
    if _asyncpg is None:
        try:
            import asyncpg
            _asyncpg = asyncpg
        except ImportError:
            logger.warning("asyncpg not installed. Install with: pip install asyncpg")
            raise
    return _asyncpg


class DatabaseConnection:
    """
    Synchronous database connection manager using psycopg2.
    Suitable for simple queries and scripts.
    """

    def __init__(self, settings: Optional[DatabaseSettings] = None):
        self.settings = settings or db_settings
        self._pool = None

    @property
    def pool(self):
        """Lazy initialization of connection pool."""
        if self._pool is None:
            psycopg2 = _get_psycopg2()
            url = self.settings.get_connection_url()
            if not url:
                raise ValueError("Database URL not configured. Set DATABASE_URL environment variable.")

            parsed = urlparse(url)
            self._pool = psycopg2.pool.ThreadedConnectionPool(
                minconn=1,
                maxconn=self.settings.db_pool_size,
                host=parsed.hostname,
                port=parsed.port or 5432,
                database=parsed.path.lstrip("/").split("?")[0],
                user=parsed.username,
                password=parsed.password,
                sslmode=self.settings.db_sslmode,
            )
            logger.info(f"Database connection pool created for {parsed.hostname}")

        return self._pool

    @contextmanager
    def get_connection(self) -> Generator:
        """Get a connection from the pool."""
        conn = self.pool.getconn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            self.pool.putconn(conn)

    def execute(self, query: str, params: tuple = None) -> list:
        """Execute a query and return results."""
        with self.get_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(query, params)
                if cur.description:
                    return cur.fetchall()
                return []

    def execute_many(self, query: str, params_list: list) -> None:
        """Execute a query with multiple parameter sets."""
        with self.get_connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(query, params_list)

    def close(self):
        """Close the connection pool."""
        if self._pool:
            self._pool.closeall()
            self._pool = None
            logger.info("Database connection pool closed")


class AsyncDatabaseConnection:
    """
    Asynchronous database connection manager using asyncpg.
    Suitable for FastAPI endpoints and async operations.
    """

    def __init__(self, settings: Optional[DatabaseSettings] = None):
        self.settings = settings or db_settings
        self._pool = None

    async def get_pool(self):
        """Lazy initialization of async connection pool."""
        if self._pool is None:
            asyncpg = _get_asyncpg()
            url = self.settings.get_connection_url()
            if not url:
                raise ValueError("Database URL not configured. Set DATABASE_URL environment variable.")

            self._pool = await asyncpg.create_pool(
                url,
                min_size=1,
                max_size=self.settings.db_pool_size,
                max_inactive_connection_lifetime=self.settings.db_pool_recycle,
                command_timeout=self.settings.db_statement_timeout / 1000,  # Convert to seconds
            )
            logger.info("Async database connection pool created")

        return self._pool

    @asynccontextmanager
    async def get_connection(self) -> AsyncGenerator:
        """Get a connection from the async pool."""
        pool = await self.get_pool()
        async with pool.acquire() as conn:
            yield conn

    async def execute(self, query: str, *args) -> str:
        """Execute a query (INSERT, UPDATE, DELETE)."""
        async with self.get_connection() as conn:
            return await conn.execute(query, *args)

    async def fetch(self, query: str, *args) -> list:
        """Execute a query and fetch all results."""
        async with self.get_connection() as conn:
            return await conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args) -> Optional[Any]:
        """Execute a query and fetch a single row."""
        async with self.get_connection() as conn:
            return await conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args) -> Optional[Any]:
        """Execute a query and fetch a single value."""
        async with self.get_connection() as conn:
            return await conn.fetchval(query, *args)

    async def get_user_preferences(self, user_id: str) -> dict[str, Any]:
        """Get one user's preference document from PostgreSQL."""
        value = await self.fetchval(
            "SELECT preferences FROM user_preferences WHERE user_id = $1",
            user_id,
        )
        if value is None:
            return {}
        return json.loads(value) if isinstance(value, str) else dict(value)

    async def save_user_preferences(self, user_id: str, preferences: dict[str, Any]) -> None:
        """Upsert one user's preference document in PostgreSQL."""
        await self.execute(
            """
            INSERT INTO user_preferences (user_id, preferences, updated_at)
            VALUES ($1, $2::jsonb, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id) DO UPDATE SET
                preferences = EXCLUDED.preferences,
                updated_at = CURRENT_TIMESTAMP
            """,
            user_id,
            json.dumps(preferences),
        )

    async def get_saved_parcels(self, user_id: str) -> list[dict[str, Any]]:
        """Get saved parcels for one authenticated user from PostgreSQL."""
        rows = await self.fetch(
            "SELECT * FROM saved_parcels WHERE user_id = $1 ORDER BY updated_at DESC, id DESC",
            user_id,
        )
        return [dict(row) for row in rows]

    async def get_saved_parcel(self, parcel_id: int, user_id: str) -> Optional[dict[str, Any]]:
        """Get one saved parcel only when it belongs to the authenticated user."""
        row = await self.fetchrow(
            "SELECT * FROM saved_parcels WHERE id = $1 AND user_id = $2",
            parcel_id,
            user_id,
        )
        return dict(row) if row else None

    async def save_parcel(self, user_id: str, parcel: dict[str, Any]) -> int:
        """Persist a version-aware saved parcel in PostgreSQL."""
        identity_id = parcel.get("parcel_identity_id")
        version_id = parcel.get("parcel_version_id")
        identity_id = UUID(str(identity_id)) if identity_id else None
        version_id = UUID(str(version_id)) if version_id else None
        row = await self.fetchrow(
            """
            INSERT INTO saved_parcels (
                user_id, source, source_key, national_reference,
                parcel_identity_id, parcel_version_id, dataset_version,
                label, notes, status, priority, tags, is_favorite, geometry,
                hazard_alerts_opt_in
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, CAST($12 AS jsonb), $13, CAST($14 AS jsonb), $15)
            RETURNING id
            """,
            user_id,
            parcel["source"],
            parcel.get("source_key"),
            parcel.get("national_reference"),
            identity_id,
            version_id,
            parcel.get("dataset_version"),
            parcel.get("label"),
            parcel.get("notes"),
            parcel.get("status") or "new",
            parcel.get("priority"),
            json.dumps(parcel.get("tags") or []),
            bool(parcel.get("is_favorite")),
            json.dumps(parcel["geometry"]) if parcel.get("geometry") is not None else None,
            bool(parcel.get("hazard_alerts_opt_in")),
        )
        return int(row["id"])

    async def update_saved_parcel(self, parcel_id: int, user_id: str, **fields: Any) -> bool:
        """Update allowed saved-parcel fields while enforcing ownership."""
        allowed = {
            "parcel_version_id", "dataset_version", "label", "notes", "status", "priority", "tags", "is_favorite", "hazard_alerts_opt_in",
        }
        updates = [
            (name, value)
            for name, value in fields.items()
            if name in allowed and (value is not None or name in {"notes", "priority"})
        ]
        if not updates:
            return False

        params: list[Any] = []
        assignments: list[str] = []
        for name, value in updates:
            if name == "parcel_version_id":
                value = UUID(str(value))
            elif name == "tags":
                value = json.dumps(value)
            elif name == "is_favorite":
                value = bool(value)
            elif name == "hazard_alerts_opt_in":
                value = bool(value)
            params.append(value)
            cast = "::jsonb" if name == "tags" else ""
            assignments.append(f"{name} = ${len(params)}{cast}")

        if fields.get("hazard_alerts_opt_in") is False:
            assignments.append("hazard_alert_status = '{}'::jsonb")

        id_position = len(params) + 1
        user_position = id_position + 1
        params.extend([parcel_id, user_id])
        row = await self.fetchrow(
            f"""
            UPDATE saved_parcels
            SET {', '.join(assignments)}, updated_at = CURRENT_TIMESTAMP
            WHERE id = ${id_position} AND user_id = ${user_position}
            RETURNING id
            """,
            *params,
        )
        return row is not None

    async def delete_saved_parcel(self, parcel_id: int, user_id: str) -> bool:
        """Delete one saved parcel only when it belongs to the user."""
        async with self.get_connection() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT id FROM saved_parcels WHERE id = $1 AND user_id = $2 FOR UPDATE",
                    parcel_id,
                    user_id,
                )
                if row is None:
                    return False
                events = await conn.fetch(
                    "SELECT notification_id FROM parcel_hazard_alert_events WHERE saved_parcel_id = $1",
                    parcel_id,
                )
                for event in events:
                    if event.get("notification_id") is not None:
                        await conn.execute("DELETE FROM notifications WHERE id = $1", event["notification_id"])
                await conn.execute(
                    "DELETE FROM parcel_hazard_alert_events WHERE saved_parcel_id = $1",
                    parcel_id,
                )
                await conn.execute(
                    "DELETE FROM saved_parcels WHERE id = $1 AND user_id = $2",
                    parcel_id,
                    user_id,
                )
                return True

    async def close(self, *, timeout: float = 5.0) -> None:
        """Close the pool, terminating connections if graceful shutdown times out."""
        pool = self._pool
        if pool is None:
            return
        try:
            # Pool.close() also waits for borrowed connections to be released.
            await asyncio.wait_for(pool.close(), timeout=timeout)
        except TimeoutError:
            pool.terminate()
            logger.warning("Async database connection pool close timed out; connections terminated")
        except (Exception, asyncio.CancelledError):
            pool.terminate()
            raise
        else:
            logger.info("Async database connection pool closed")
        finally:
            # asyncpg terminates a failed pool; never cache it for later use.
            self._pool = None


# Global connection instances (lazy initialized)
_sync_db: Optional[DatabaseConnection] = None
_async_db: Optional[AsyncDatabaseConnection] = None


def get_db() -> DatabaseConnection:
    """Get the global synchronous database connection."""
    global _sync_db
    if _sync_db is None:
        _sync_db = DatabaseConnection()
    return _sync_db


def get_async_db() -> AsyncDatabaseConnection:
    """Get the global asynchronous database connection."""
    global _async_db
    if _async_db is None:
        _async_db = AsyncDatabaseConnection()
    return _async_db


async def _init_document_archives(async_db: AsyncDatabaseConnection) -> bool:
    """Create the parcel document archive when its canonical parent exists.

    ``canonical_documents`` is provisioned by aecs4u-domain and is never
    created here. Without it only document archiving is unavailable; the other
    application tables must still be initialized.
    """
    if await async_db.fetchval("SELECT to_regclass('canonical_documents')::text") is None:
        logger.warning(
            "Parcel document archive is unavailable: canonical_documents is missing. "
            "Provision the aecs4u-domain canonical schema in this database, then restart."
        )
        return False

    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS parcel_document_archives (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            owner_user_id VARCHAR(255) NOT NULL,
            parcel_reference VARCHAR(512) NOT NULL,
            document_type VARCHAR(80) NOT NULL,
            title VARCHAR(255) NOT NULL,
            canonical_document_id UUID REFERENCES canonical_documents(id) ON DELETE SET NULL,
            inputs JSONB NOT NULL DEFAULT '{}'::jsonb,
            snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
            dataset_versions JSONB NOT NULL DEFAULT '{}'::jsonb,
            calculation_versions JSONB NOT NULL DEFAULT '{}'::jsonb,
            source_dates JSONB NOT NULL DEFAULT '{}'::jsonb,
            report_id VARCHAR(80) NOT NULL UNIQUE,
            renderer_version VARCHAR(80) NOT NULL,
            template_version VARCHAR(80) NOT NULL,
            content_sha256 VARCHAR(64),
            storage_key TEXT,
            size_bytes BIGINT,
            status VARCHAR(20) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'ready', 'failed')),
            delete_requested BOOLEAN NOT NULL DEFAULT FALSE,
            idempotency_key VARCHAR(128),
            expires_at TIMESTAMPTZ NOT NULL DEFAULT (CURRENT_TIMESTAMP + INTERVAL '30 days'),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_parcel_document_owner_idempotency UNIQUE (owner_user_id, idempotency_key)
        )
    """)
    await async_db.execute("""
        ALTER TABLE parcel_document_archives
        ADD COLUMN IF NOT EXISTS delete_requested BOOLEAN NOT NULL DEFAULT FALSE
    """)
    await async_db.execute("""
        ALTER TABLE parcel_document_archives
        ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ
    """)
    await async_db.execute("""
        UPDATE parcel_document_archives
        SET expires_at = created_at + INTERVAL '30 days'
        WHERE expires_at IS NULL
    """)
    await async_db.execute("""
        ALTER TABLE parcel_document_archives
        ALTER COLUMN expires_at SET NOT NULL
    """)
    await async_db.execute("""
        ALTER TABLE parcel_document_archives
        ADD COLUMN IF NOT EXISTS source_dates JSONB NOT NULL DEFAULT '{}'::jsonb
    """)
    await async_db.execute("""
        ALTER TABLE parcel_document_archives
        ADD COLUMN IF NOT EXISTS calculation_versions JSONB NOT NULL DEFAULT '{}'::jsonb
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_parcel_document_owner_created
        ON parcel_document_archives (owner_user_id, created_at DESC, id DESC)
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_parcel_document_owner_parcel
        ON parcel_document_archives (owner_user_id, parcel_reference, created_at DESC)
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_parcel_document_expiry
        ON parcel_document_archives (expires_at, id)
    """)
    return True


async def init_database():
    """
    Initialize database tables.
    Call this on application startup.
    """
    async_db = get_async_db()

    # Create tables if they don't exist
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS user_preferences (
            id SERIAL PRIMARY KEY,
            user_id VARCHAR(255) UNIQUE NOT NULL,
            preferences JSONB DEFAULT '{}',
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        )
    """)

    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS saved_maps (
            id SERIAL PRIMARY KEY,
            user_id VARCHAR(255) NOT NULL,
            name VARCHAR(255) NOT NULL,
            description TEXT,
            map_config JSONB NOT NULL,
            layers JSONB DEFAULT '[]',
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        )
    """)

    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS saved_parcels (
            id SERIAL PRIMARY KEY,
            user_id VARCHAR(255) NOT NULL,
            source VARCHAR(100) NOT NULL,
            source_key VARCHAR(512),
            national_reference VARCHAR(512),
            parcel_identity_id UUID,
            parcel_version_id UUID,
            dataset_version VARCHAR(128),
            label VARCHAR(255),
            notes TEXT,
            status VARCHAR(64) NOT NULL DEFAULT 'new',
            priority INTEGER,
            tags JSONB DEFAULT '[]',
            is_favorite BOOLEAN NOT NULL DEFAULT FALSE,
            hazard_alerts_opt_in BOOLEAN NOT NULL DEFAULT FALSE,
            hazard_alert_status JSONB NOT NULL DEFAULT '{}'::jsonb,
            geometry JSONB,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, parcel_identity_id, dataset_version)
        )
    """)

    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS cadastral_queries (
            id SERIAL PRIMARY KEY,
            user_id VARCHAR(255),
            query_params JSONB NOT NULL,
            result_count INTEGER,
            executed_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        )
    """)

    await async_db.execute("""
        ALTER TABLE saved_parcels ADD COLUMN IF NOT EXISTS status VARCHAR(64) NOT NULL DEFAULT 'new'
    """)

    await async_db.execute("""
        ALTER TABLE saved_parcels ADD COLUMN IF NOT EXISTS priority INTEGER
    """)

    await async_db.execute("""
        ALTER TABLE saved_parcels ADD COLUMN IF NOT EXISTS tags JSONB DEFAULT '[]'
    """)

    await async_db.execute("""
        ALTER TABLE saved_parcels ADD COLUMN IF NOT EXISTS is_favorite BOOLEAN NOT NULL DEFAULT FALSE
    """)

    await async_db.execute("""
        ALTER TABLE saved_parcels ADD COLUMN IF NOT EXISTS hazard_alerts_opt_in BOOLEAN NOT NULL DEFAULT FALSE
    """)

    await async_db.execute("""
        ALTER TABLE saved_parcels ADD COLUMN IF NOT EXISTS hazard_alert_status JSONB NOT NULL DEFAULT '{}'::jsonb
    """)

    await _init_document_archives(async_db)
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS parcel_hazard_alert_events (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            owner_user_id VARCHAR(255) NOT NULL,
            saved_parcel_id BIGINT NOT NULL,
            parcel_reference VARCHAR(512) NOT NULL,
            source VARCHAR(32) NOT NULL,
            source_event_id VARCHAR(512) NOT NULL,
            severity VARCHAR(32) NOT NULL,
            observed_at TIMESTAMPTZ,
            notification_id BIGINT,
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            status VARCHAR(20) NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'resolved')),
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            resolved_at TIMESTAMPTZ,
            resolution_source VARCHAR(20),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_parcel_hazard_event
                UNIQUE (saved_parcel_id, source, source_event_id, severity)
        )
    """)
    await async_db.execute("""
        ALTER TABLE parcel_hazard_alert_events
        ADD COLUMN IF NOT EXISTS status VARCHAR(20) NOT NULL DEFAULT 'active'
    """)
    await async_db.execute("""
        ALTER TABLE parcel_hazard_alert_events
        ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    """)
    await async_db.execute("""
        ALTER TABLE parcel_hazard_alert_events
        ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ
    """)
    await async_db.execute("""
        ALTER TABLE parcel_hazard_alert_events
        ADD COLUMN IF NOT EXISTS resolution_source VARCHAR(20)
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_parcel_hazard_owner_created
        ON parcel_hazard_alert_events (owner_user_id, created_at DESC, id DESC)
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_parcel_hazard_parcel_created
        ON parcel_hazard_alert_events (saved_parcel_id, created_at DESC)
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_parcel_hazard_resolved_expiry
        ON parcel_hazard_alert_events (resolved_at, id)
        WHERE status = 'resolved'
    """)
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS parcel_alert_job_state (
            job_name VARCHAR(80) PRIMARY KEY,
            last_saved_parcel_id BIGINT NOT NULL DEFAULT 0,
            run_started_at TIMESTAMPTZ,
            run_completed_at TIMESTAMPTZ,
            last_status VARCHAR(20) NOT NULL DEFAULT 'never',
            last_result JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS pvgis_rooftop_cache (
            cache_key VARCHAR(64) PRIMARY KEY,
            latitude NUMERIC(9, 5) NOT NULL,
            longitude NUMERIC(9, 5) NOT NULL,
            tilt_degrees NUMERIC(5, 2) NOT NULL,
            azimuth_degrees NUMERIC(6, 2) NOT NULL,
            model_version VARCHAR(80) NOT NULL,
            parameters JSONB NOT NULL,
            payload JSONB NOT NULL,
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMPTZ NOT NULL
        )
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_pvgis_rooftop_cache_expiry
        ON pvgis_rooftop_cache (expires_at)
    """)
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS pvgis_api_request_budget (
            budget_key BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (budget_key),
            token_balance NUMERIC NOT NULL DEFAULT 5
                CHECK (token_balance >= 0 AND token_balance <= 5),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    await async_db.execute("""
        INSERT INTO pvgis_api_request_budget (budget_key, token_balance)
        VALUES (TRUE, 5)
        ON CONFLICT (budget_key) DO NOTHING
    """)
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS pvgis_api_request_slots (
            slot_id SMALLINT PRIMARY KEY CHECK (slot_id BETWEEN 0 AND 5),
            lease_owner UUID,
            lease_until TIMESTAMPTZ,
            CHECK ((lease_owner IS NULL) = (lease_until IS NULL))
        )
    """)
    await async_db.execute("""
        INSERT INTO pvgis_api_request_slots (slot_id)
        SELECT slot_id::smallint FROM generate_series(0, 5) AS series(slot_id)
        ON CONFLICT (slot_id) DO NOTHING
    """)
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS worldpop_parcel_population_cache (
            cache_key VARCHAR(64) PRIMARY KEY,
            geometry_sha256 VARCHAR(64) NOT NULL,
            dataset_version VARCHAR(160) NOT NULL,
            data_year INTEGER NOT NULL,
            payload JSONB NOT NULL,
            fetched_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMPTZ NOT NULL
        )
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_worldpop_parcel_population_expiry
        ON worldpop_parcel_population_cache (expires_at)
    """)
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS worldpop_api_request_windows (
            period VARCHAR(10) NOT NULL CHECK (period IN ('minute', 'day')),
            window_start TIMESTAMPTZ NOT NULL,
            request_count INTEGER NOT NULL DEFAULT 0 CHECK (request_count >= 0),
            PRIMARY KEY (period, window_start)
        )
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_worldpop_api_request_windows_start
        ON worldpop_api_request_windows (window_start)
    """)
    await async_db.execute("""
        CREATE TABLE IF NOT EXISTS worldpop_api_request_slots (
            slot_id SMALLINT PRIMARY KEY CHECK (slot_id BETWEEN 0 AND 2),
            lease_owner UUID,
            lease_until TIMESTAMPTZ,
            CHECK ((lease_owner IS NULL) = (lease_until IS NULL))
        )
    """)
    await async_db.execute("""
        INSERT INTO worldpop_api_request_slots (slot_id)
        VALUES (0), (1), (2)
        ON CONFLICT (slot_id) DO NOTHING
    """)
    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_worldpop_api_request_slots_lease
        ON worldpop_api_request_slots (lease_until)
    """)

    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_saved_maps_user_id ON saved_maps(user_id)
    """)

    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_saved_parcels_user_id ON saved_parcels(user_id)
    """)

    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_saved_parcels_identity ON saved_parcels(parcel_identity_id)
    """)

    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_saved_parcels_status ON saved_parcels(user_id, status)
    """)

    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_saved_parcels_priority ON saved_parcels(user_id, priority)
    """)

    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_saved_parcels_favorite ON saved_parcels(user_id) WHERE is_favorite
    """)

    await async_db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_saved_parcels_identity_dataset
        ON saved_parcels(user_id, parcel_identity_id, COALESCE(dataset_version, ''))
        WHERE parcel_identity_id IS NOT NULL
    """)

    await async_db.execute("""
        CREATE INDEX IF NOT EXISTS idx_cadastral_queries_user_id ON cadastral_queries(user_id)
    """)

    logger.info("Database tables initialized")


async def close_database():
    """
    Close database connections.
    Call this on application shutdown.
    """
    global _sync_db, _async_db

    if _async_db:
        await _async_db.close()
        _async_db = None

    if _sync_db:
        _sync_db.close()
        _sync_db = None

    logger.info("Database connections closed")


def is_database_configured() -> bool:
    """Check if database is configured."""
    return db_settings.get_connection_url() is not None
