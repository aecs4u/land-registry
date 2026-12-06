"""
SQLite database module for local development and offline use.

Provides a lightweight local database for:
- User preferences and saved maps
- Drawn polygons and geometries
- Cadastral query cache
- File download tracking

This is used when Neon PostgreSQL is not available (local development).
"""

import os
import json
import sqlite3
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any, Generator

from land_registry.config import db_settings

logger = logging.getLogger(__name__)


def get_sqlite_path() -> str:
    """Get the absolute path to the SQLite database."""
    root_folder = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(root_folder, "..", db_settings.sqlite_path)


class SQLiteDatabase:
    """
    SQLite database connection manager for local development.
    Thread-safe with connection pooling via check_same_thread=False.
    """

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or get_sqlite_path()
        self._ensure_database_exists()
        self._upgrade_database()

    def _ensure_database_exists(self):
        """Ensure the database file and directory exist."""
        db_dir = os.path.dirname(self.db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)

        # Check if database needs initialization by looking for tables
        needs_init = not os.path.exists(self.db_path)
        if not needs_init:
            # File exists, check if it has tables
            try:
                conn = sqlite3.connect(self.db_path)
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='user_preferences'")
                if cursor.fetchone() is None:
                    needs_init = True
                conn.close()
            except Exception:
                needs_init = True

        if needs_init:
            logger.info(f"Initializing SQLite database at {self.db_path}")
            self._init_database()

    def _init_database(self):
        """Initialize the database schema."""
        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Enable foreign keys
            cursor.execute("PRAGMA foreign_keys = ON")

            # Create tables
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS user_preferences (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT UNIQUE NOT NULL,
                    preferences TEXT DEFAULT '{}',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS saved_maps (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    description TEXT,
                    map_config TEXT NOT NULL,
                    layers TEXT DEFAULT '[]',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS saved_parcels (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    source TEXT NOT NULL,
                    source_key TEXT,
                    national_reference TEXT,
                    parcel_identity_id TEXT,
                    parcel_version_id TEXT,
                    dataset_version TEXT,
                    label TEXT,
                    notes TEXT,
                    status TEXT NOT NULL DEFAULT 'new',
                    priority INTEGER,
                    tags TEXT DEFAULT '[]',
                    is_favorite INTEGER NOT NULL DEFAULT 0,
                    hazard_alerts_opt_in INTEGER NOT NULL DEFAULT 0,
                    geometry TEXT,
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, parcel_identity_id, dataset_version)
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS cadastral_queries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT,
                    query_params TEXT NOT NULL,
                    result_count INTEGER,
                    executed_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS drawn_polygons (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT,
                    name TEXT,
                    description TEXT,
                    geojson TEXT NOT NULL,
                    polygon_type TEXT DEFAULT 'polygon',
                    area_sqm REAL,
                    centroid_lat REAL,
                    centroid_lng REAL,
                    color TEXT DEFAULT '#3388ff',
                    is_visible INTEGER DEFAULT 1,
                    tags TEXT DEFAULT '[]',
                    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            self._ensure_zone_tables(cursor)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS cadastral_cache (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    s3_key TEXT UNIQUE NOT NULL,
                    file_type TEXT,
                    regione TEXT,
                    provincia TEXT,
                    comune TEXT,
                    file_size INTEGER,
                    last_modified TEXT,
                    is_available INTEGER DEFAULT 1,
                    cached_at TEXT DEFAULT CURRENT_TIMESTAMP,
                    expires_at TEXT
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS parcel_enrichment_read_model (
                    parcel_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    source_fingerprint TEXT,
                    refreshed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    description TEXT,
                    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Create indexes
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_maps_user_id ON saved_maps(user_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_parcels_user_id ON saved_parcels(user_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_parcels_identity ON saved_parcels(parcel_identity_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_parcels_status ON saved_parcels(user_id, status)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_parcels_priority ON saved_parcels(user_id, priority)")
            cursor.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_saved_parcels_identity_dataset
                ON saved_parcels(user_id, parcel_identity_id, COALESCE(dataset_version, ''))
                WHERE parcel_identity_id IS NOT NULL
                """
            )
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_cadastral_queries_user_id ON cadastral_queries(user_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_drawn_polygons_user_id ON drawn_polygons(user_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_cadastral_cache_comune ON cadastral_cache(regione, provincia, comune)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_parcel_enrichment_refreshed ON parcel_enrichment_read_model(refreshed_at)")

            conn.commit()
            logger.info(f"SQLite database initialized at {self.db_path}")

    def _ensure_zone_tables(self, cursor: sqlite3.Cursor) -> None:
        """Ensure normalized zone and microzone tables exist."""
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS zones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                name TEXT,
                description TEXT,
                geojson TEXT NOT NULL,
                zone_type TEXT DEFAULT 'polygon',
                area_sqm REAL,
                centroid_lat REAL,
                centroid_lng REAL,
                color TEXT DEFAULT '#3388ff',
                is_visible INTEGER DEFAULT 1,
                tags TEXT DEFAULT '[]',
                legacy_polygon_id INTEGER UNIQUE,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS microzones (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                zone_id INTEGER NOT NULL,
                user_id TEXT,
                name TEXT,
                description TEXT,
                geojson TEXT NOT NULL,
                microzone_type TEXT DEFAULT 'polygon',
                area_sqm REAL,
                centroid_lat REAL,
                centroid_lng REAL,
                color TEXT DEFAULT '#3388ff',
                is_visible INTEGER DEFAULT 1,
                tags TEXT DEFAULT '[]',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(zone_id) REFERENCES zones(id) ON DELETE CASCADE
            )
        """)

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_zones_user_id ON zones(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_zones_visibility ON zones(is_visible)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_microzones_zone_id ON microzones(zone_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_microzones_user_id ON microzones(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_microzones_visibility ON microzones(is_visible)")

    def _migrate_drawn_polygons_to_zones(self, cursor: sqlite3.Cursor) -> None:
        """Backfill zones from legacy drawn_polygons table when needed."""
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='drawn_polygons'")
        if cursor.fetchone() is None:
            return

        cursor.execute("SELECT COUNT(*) AS count FROM zones")
        zones_count = cursor.fetchone()["count"]
        if zones_count > 0:
            return

        cursor.execute("""
            INSERT INTO zones (
                user_id, name, description, geojson, zone_type, area_sqm,
                centroid_lat, centroid_lng, color, is_visible, tags,
                legacy_polygon_id, created_at, updated_at
            )
            SELECT
                user_id,
                name,
                description,
                geojson,
                polygon_type,
                area_sqm,
                centroid_lat,
                centroid_lng,
                color,
                is_visible,
                tags,
                id,
                created_at,
                updated_at
            FROM drawn_polygons
        """)

        cursor.execute("SELECT COUNT(*) AS count FROM zones")
        migrated = cursor.fetchone()["count"]
        if migrated > 0:
            logger.info(f"Migrated {migrated} legacy drawn_polygons records into zones")

    def _upgrade_database(self):
        """Run schema upgrades for existing databases."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute("PRAGMA table_info(drawn_polygons)")
                existing_columns = {row['name'] for row in cursor.fetchall()}

                if 'color' not in existing_columns:
                    cursor.execute("ALTER TABLE drawn_polygons ADD COLUMN color TEXT DEFAULT '#3388ff'")
                    logger.info("Added 'color' column to drawn_polygons")
                if 'is_visible' not in existing_columns:
                    cursor.execute("ALTER TABLE drawn_polygons ADD COLUMN is_visible INTEGER DEFAULT 1")
                    logger.info("Added 'is_visible' column to drawn_polygons")
                if 'tags' not in existing_columns:
                    cursor.execute("ALTER TABLE drawn_polygons ADD COLUMN tags TEXT DEFAULT '[]'")
                    logger.info("Added 'tags' column to drawn_polygons")

                self._ensure_zone_tables(cursor)
                self._migrate_drawn_polygons_to_zones(cursor)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS saved_parcels (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT NOT NULL,
                        source TEXT NOT NULL,
                        source_key TEXT,
                        national_reference TEXT,
                        parcel_identity_id TEXT,
                        parcel_version_id TEXT,
                        dataset_version TEXT,
                        label TEXT,
                        notes TEXT,
                        status TEXT NOT NULL DEFAULT 'new',
                        priority INTEGER,
                        tags TEXT DEFAULT '[]',
                        is_favorite INTEGER NOT NULL DEFAULT 0,
                        hazard_alerts_opt_in INTEGER NOT NULL DEFAULT 0,
                        geometry TEXT,
                        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE(user_id, parcel_identity_id, dataset_version)
                    )
                """)
                cursor.execute("PRAGMA table_info(saved_parcels)")
                saved_parcel_columns = {row['name'] for row in cursor.fetchall()}
                if 'status' not in saved_parcel_columns:
                    cursor.execute("ALTER TABLE saved_parcels ADD COLUMN status TEXT NOT NULL DEFAULT 'new'")
                    logger.info("Added 'status' column to saved_parcels")
                if 'priority' not in saved_parcel_columns:
                    cursor.execute("ALTER TABLE saved_parcels ADD COLUMN priority INTEGER")
                    logger.info("Added 'priority' column to saved_parcels")
                if 'tags' not in saved_parcel_columns:
                    cursor.execute("ALTER TABLE saved_parcels ADD COLUMN tags TEXT DEFAULT '[]'")
                    logger.info("Added 'tags' column to saved_parcels")
                if 'is_favorite' not in saved_parcel_columns:
                    cursor.execute("ALTER TABLE saved_parcels ADD COLUMN is_favorite INTEGER NOT NULL DEFAULT 0")
                    logger.info("Added 'is_favorite' column to saved_parcels")
                if 'hazard_alerts_opt_in' not in saved_parcel_columns:
                    cursor.execute("ALTER TABLE saved_parcels ADD COLUMN hazard_alerts_opt_in INTEGER NOT NULL DEFAULT 0")
                    logger.info("Added 'hazard_alerts_opt_in' column to saved_parcels")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_parcels_user_id ON saved_parcels(user_id)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_parcels_identity ON saved_parcels(parcel_identity_id)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_parcels_status ON saved_parcels(user_id, status)")
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_saved_parcels_priority ON saved_parcels(user_id, priority)")
                cursor.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS uq_saved_parcels_identity_dataset
                    ON saved_parcels(user_id, parcel_identity_id, COALESCE(dataset_version, ''))
                    WHERE parcel_identity_id IS NOT NULL
                    """
                )
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS parcel_enrichment_read_model (
                        parcel_key TEXT PRIMARY KEY,
                        payload TEXT NOT NULL,
                        source_fingerprint TEXT,
                        refreshed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("CREATE INDEX IF NOT EXISTS idx_parcel_enrichment_refreshed ON parcel_enrichment_read_model(refreshed_at)")

                conn.commit()
        except Exception as e:
            logger.warning(f"Database upgrade check failed (non-fatal): {e}")

    @contextmanager
    def get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        """Get a database connection with automatic commit/rollback."""
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row  # Return rows as dict-like objects
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def execute(self, query: str, params: tuple = ()) -> List[sqlite3.Row]:
        """Execute a query and return results."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return cursor.fetchall()

    def execute_one(self, query: str, params: tuple = ()) -> Optional[sqlite3.Row]:
        """Execute a query and return a single result."""
        results = self.execute(query, params)
        return results[0] if results else None

    def execute_insert(self, query: str, params: tuple = ()) -> int:
        """Execute an INSERT and return the last row ID."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return cursor.lastrowid

    # -------------------------------------------------------------------------
    # Parcel enrichment read model
    # -------------------------------------------------------------------------

    def get_parcel_enrichment(self, parcel_key: str) -> Optional[Dict[str, Any]]:
        """Return one materialized parcel-enrichment payload, if present."""
        row = self.execute_one(
            "SELECT parcel_key, payload, source_fingerprint, refreshed_at "
            "FROM parcel_enrichment_read_model WHERE parcel_key = ?",
            (parcel_key,),
        )
        if not row:
            return None
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError, json.JSONDecodeError):
            logger.warning("Invalid parcel enrichment payload for %s", parcel_key)
            return None
        if not isinstance(payload, dict):
            return None
        payload["read_model"] = {
            "key": row["parcel_key"],
            "source_fingerprint": row["source_fingerprint"],
            "refreshed_at": row["refreshed_at"],
            "cached": True,
        }
        return payload

    def upsert_parcel_enrichment(
        self,
        parcel_key: str,
        payload: Dict[str, Any],
        source_fingerprint: Optional[str] = None,
    ) -> None:
        """Atomically replace one parcel-enrichment read-model row."""
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
        with self.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO parcel_enrichment_read_model
                    (parcel_key, payload, source_fingerprint, refreshed_at, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT(parcel_key) DO UPDATE SET
                    payload = excluded.payload,
                    source_fingerprint = excluded.source_fingerprint,
                    refreshed_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (parcel_key, serialized, source_fingerprint),
            )

    def trim_parcel_enrichment_cache(self, key_suffix: str, max_rows: int = 500) -> None:
        """Bound one namespaced read-model cache without evicting other entries."""
        if not key_suffix or max_rows < 1:
            raise ValueError("key_suffix and a positive max_rows are required")
        with self.get_connection() as conn:
            conn.execute(
                """
                DELETE FROM parcel_enrichment_read_model
                WHERE substr(parcel_key, -length(?)) = ?
                  AND parcel_key NOT IN (
                      SELECT parcel_key
                      FROM parcel_enrichment_read_model
                      WHERE substr(parcel_key, -length(?)) = ?
                      ORDER BY refreshed_at DESC
                      LIMIT ?
                  )
                """,
                (key_suffix, key_suffix, key_suffix, key_suffix, max_rows),
            )

    # -------------------------------------------------------------------------
    # User Preferences
    # -------------------------------------------------------------------------

    def get_user_preferences(self, user_id: str) -> Dict[str, Any]:
        """Get user preferences as a dictionary."""
        row = self.execute_one(
            "SELECT preferences FROM user_preferences WHERE user_id = ?",
            (user_id,)
        )
        if row:
            return json.loads(row["preferences"])
        return {}

    def save_user_preferences(self, user_id: str, preferences: Dict[str, Any]) -> None:
        """Save user preferences."""
        prefs_json = json.dumps(preferences)
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO user_preferences (user_id, preferences, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(user_id) DO UPDATE SET
                    preferences = excluded.preferences,
                    updated_at = CURRENT_TIMESTAMP
            """, (user_id, prefs_json))

    # -------------------------------------------------------------------------
    # Saved Maps
    # -------------------------------------------------------------------------

    def get_saved_maps(self, user_id: str) -> List[Dict[str, Any]]:
        """Get all saved maps for a user."""
        rows = self.execute(
            "SELECT * FROM saved_maps WHERE user_id = ? ORDER BY updated_at DESC",
            (user_id,)
        )
        return [dict(row) for row in rows]

    def get_saved_map(self, map_id: int) -> Optional[Dict[str, Any]]:
        """Get a specific saved map."""
        row = self.execute_one("SELECT * FROM saved_maps WHERE id = ?", (map_id,))
        return dict(row) if row else None

    def save_map(
        self,
        user_id: str,
        name: str,
        map_config: Dict[str, Any],
        description: str = None,
        layers: List[Dict] = None
    ) -> int:
        """Save a new map configuration."""
        return self.execute_insert("""
            INSERT INTO saved_maps (user_id, name, description, map_config, layers)
            VALUES (?, ?, ?, ?, ?)
        """, (
            user_id,
            name,
            description,
            json.dumps(map_config),
            json.dumps(layers or [])
        ))

    def update_saved_map(
        self,
        map_id: int,
        name: str = None,
        map_config: Dict[str, Any] = None,
        description: str = None,
        layers: List[Dict] = None
    ) -> None:
        """Update an existing saved map."""
        updates = []
        params = []

        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        if map_config is not None:
            updates.append("map_config = ?")
            params.append(json.dumps(map_config))
        if layers is not None:
            updates.append("layers = ?")
            params.append(json.dumps(layers))

        if updates:
            updates.append("updated_at = CURRENT_TIMESTAMP")
            params.append(map_id)
            query = f"UPDATE saved_maps SET {', '.join(updates)} WHERE id = ?"
            self.execute(query, tuple(params))

    def delete_saved_map(self, map_id: int) -> None:
        """Delete a saved map."""
        self.execute("DELETE FROM saved_maps WHERE id = ?", (map_id,))

    # -------------------------------------------------------------------------
    # Saved Parcels
    # -------------------------------------------------------------------------

    def get_saved_parcels(self, user_id: str) -> List[Dict[str, Any]]:
        """Get saved parcels for one user, newest first."""
        rows = self.execute(
            "SELECT * FROM saved_parcels WHERE user_id = ? ORDER BY updated_at DESC, id DESC",
            (user_id,),
        )
        return [dict(row) for row in rows]

    def get_saved_parcel(self, parcel_id: int, user_id: str) -> Optional[Dict[str, Any]]:
        """Get a saved parcel only when it belongs to the requesting user."""
        row = self.execute_one(
            "SELECT * FROM saved_parcels WHERE id = ? AND user_id = ?",
            (parcel_id, user_id),
        )
        return dict(row) if row else None

    def save_parcel(self, user_id: str, parcel: Dict[str, Any]) -> int:
        """Persist a user-owned parcel reference and its observed snapshot."""
        return self.execute_insert(
            """
            INSERT INTO saved_parcels (
                user_id, source, source_key, national_reference,
                parcel_identity_id, parcel_version_id, dataset_version,
                label, notes, status, priority, tags, is_favorite, geometry, hazard_alerts_opt_in
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id,
                parcel["source"],
                parcel.get("source_key"),
                parcel.get("national_reference"),
                parcel.get("parcel_identity_id"),
                parcel.get("parcel_version_id"),
                parcel.get("dataset_version"),
                parcel.get("label"),
                parcel.get("notes"),
                parcel.get("status") or "new",
                parcel.get("priority"),
                json.dumps(parcel.get("tags") or []),
                1 if parcel.get("is_favorite") else 0,
                json.dumps(parcel["geometry"]) if parcel.get("geometry") is not None else None,
                1 if parcel.get("hazard_alerts_opt_in") else 0,
            ),
        )

    def delete_saved_parcel(self, parcel_id: int, user_id: str) -> bool:
        """Delete a saved parcel only when it belongs to the requesting user."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM saved_parcels WHERE id = ? AND user_id = ?", (parcel_id, user_id))
            return cursor.rowcount > 0

    def update_saved_parcel(self, parcel_id: int, user_id: str, **fields: Any) -> bool:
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

        assignments = [f"{name} = ?" for name, _ in updates]
        params = [
            json.dumps(value) if name == "tags" else (1 if value else 0) if name in {"is_favorite", "hazard_alerts_opt_in"} else value
            for name, value in updates
        ]
        assignments.append("updated_at = CURRENT_TIMESTAMP")
        params.extend([parcel_id, user_id])
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE saved_parcels SET {', '.join(assignments)} WHERE id = ? AND user_id = ?",
                tuple(params),
            )
            return cursor.rowcount > 0

    # -------------------------------------------------------------------------
    # Drawn Polygons
    # -------------------------------------------------------------------------

    def get_drawn_polygons(self, user_id: str = None) -> List[Dict[str, Any]]:
        """Get drawn polygons, optionally filtered by user."""
        if user_id:
            rows = self.execute(
                "SELECT * FROM drawn_polygons WHERE user_id = ? ORDER BY created_at DESC",
                (user_id,)
            )
        else:
            rows = self.execute("SELECT * FROM drawn_polygons ORDER BY created_at DESC")
        return [dict(row) for row in rows]

    def save_drawn_polygon(
        self,
        geojson: Dict[str, Any],
        user_id: str = None,
        name: str = None,
        description: str = None,
        polygon_type: str = "polygon",
        area_sqm: float = None,
        centroid_lat: float = None,
        centroid_lng: float = None,
        color: str = "#3388ff",
        tags: List[str] = None
    ) -> int:
        """Save a drawn polygon/zone."""
        return self.execute_insert("""
            INSERT INTO drawn_polygons
            (user_id, name, description, geojson, polygon_type, area_sqm,
             centroid_lat, centroid_lng, color, tags)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            name,
            description,
            json.dumps(geojson),
            polygon_type,
            area_sqm,
            centroid_lat,
            centroid_lng,
            color,
            json.dumps(tags or [])
        ))

    def get_drawn_polygon(self, polygon_id: int, user_id: str = None) -> Optional[Dict[str, Any]]:
        """Get a single drawn polygon by ID, optionally filtered by user."""
        if user_id:
            row = self.execute_one(
                "SELECT * FROM drawn_polygons WHERE id = ? AND user_id = ?",
                (polygon_id, user_id)
            )
        else:
            row = self.execute_one(
                "SELECT * FROM drawn_polygons WHERE id = ?",
                (polygon_id,)
            )
        return dict(row) if row else None

    def update_drawn_polygon(
        self,
        polygon_id: int,
        user_id: str,
        name: str = None,
        description: str = None,
        color: str = None,
        geojson: Dict[str, Any] = None,
        is_visible: bool = None,
        tags: List[str] = None,
        area_sqm: float = None,
        centroid_lat: float = None,
        centroid_lng: float = None
    ) -> bool:
        """Update a drawn polygon. Returns True if updated, False if not found."""
        updates = []
        params = []

        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        if color is not None:
            updates.append("color = ?")
            params.append(color)
        if geojson is not None:
            updates.append("geojson = ?")
            params.append(json.dumps(geojson))
        if is_visible is not None:
            updates.append("is_visible = ?")
            params.append(int(is_visible))
        if tags is not None:
            updates.append("tags = ?")
            params.append(json.dumps(tags))
        if area_sqm is not None:
            updates.append("area_sqm = ?")
            params.append(area_sqm)
        if centroid_lat is not None:
            updates.append("centroid_lat = ?")
            params.append(centroid_lat)
        if centroid_lng is not None:
            updates.append("centroid_lng = ?")
            params.append(centroid_lng)

        if not updates:
            return False

        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.extend([polygon_id, user_id])
        query = f"UPDATE drawn_polygons SET {', '.join(updates)} WHERE id = ? AND user_id = ?"

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            return cursor.rowcount > 0

    def delete_drawn_polygon(self, polygon_id: int, user_id: str = None) -> bool:
        """Delete a drawn polygon. Returns True if deleted."""
        if user_id:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "DELETE FROM drawn_polygons WHERE id = ? AND user_id = ?",
                    (polygon_id, user_id)
                )
                return cursor.rowcount > 0
        else:
            self.execute("DELETE FROM drawn_polygons WHERE id = ?", (polygon_id,))
            return True

    # -------------------------------------------------------------------------
    # Zones & Microzones (normalized schema)
    # -------------------------------------------------------------------------

    def get_zones(self, user_id: str = None) -> List[Dict[str, Any]]:
        """Get zones, optionally filtered by user."""
        select = """
            SELECT zones.*,
                   (SELECT COUNT(*) FROM microzones
                    WHERE microzones.zone_id = zones.id
                      AND microzones.user_id IS zones.user_id) AS microzone_count
            FROM zones
        """
        if user_id:
            rows = self.execute(
                select + " WHERE zones.user_id = ? ORDER BY zones.created_at DESC",
                (user_id,)
            )
        else:
            rows = self.execute(select + " ORDER BY zones.created_at DESC")
        return [dict(row) for row in rows]

    def get_zone(self, zone_id: int, user_id: str = None) -> Optional[Dict[str, Any]]:
        """Get a single zone by ID."""
        if user_id:
            row = self.execute_one(
                "SELECT * FROM zones WHERE id = ? AND user_id = ?",
                (zone_id, user_id)
            )
        else:
            row = self.execute_one("SELECT * FROM zones WHERE id = ?", (zone_id,))
        return dict(row) if row else None

    def create_zone(
        self,
        geojson: Dict[str, Any],
        user_id: str = None,
        name: str = None,
        description: str = None,
        zone_type: str = "polygon",
        area_sqm: float = None,
        centroid_lat: float = None,
        centroid_lng: float = None,
        color: str = "#3388ff",
        tags: List[str] = None
    ) -> int:
        """Create a zone record."""
        return self.execute_insert("""
            INSERT INTO zones
            (user_id, name, description, geojson, zone_type, area_sqm,
             centroid_lat, centroid_lng, color, tags)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            name,
            description,
            json.dumps(geojson),
            zone_type,
            area_sqm,
            centroid_lat,
            centroid_lng,
            color,
            json.dumps(tags or [])
        ))

    def update_zone(
        self,
        zone_id: int,
        user_id: str,
        name: str = None,
        description: str = None,
        color: str = None,
        geojson: Dict[str, Any] = None,
        is_visible: bool = None,
        tags: List[str] = None,
        area_sqm: float = None,
        centroid_lat: float = None,
        centroid_lng: float = None
    ) -> bool:
        """Update a zone. Returns True if updated, False if not found."""
        updates = []
        params = []

        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        if color is not None:
            updates.append("color = ?")
            params.append(color)
        if geojson is not None:
            updates.append("geojson = ?")
            params.append(json.dumps(geojson))
        if is_visible is not None:
            updates.append("is_visible = ?")
            params.append(int(is_visible))
        if tags is not None:
            updates.append("tags = ?")
            params.append(json.dumps(tags))
        if area_sqm is not None:
            updates.append("area_sqm = ?")
            params.append(area_sqm)
        if centroid_lat is not None:
            updates.append("centroid_lat = ?")
            params.append(centroid_lat)
        if centroid_lng is not None:
            updates.append("centroid_lng = ?")
            params.append(centroid_lng)

        if not updates:
            return False

        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.extend([zone_id, user_id])
        query = f"UPDATE zones SET {', '.join(updates)} WHERE id = ? AND user_id = ?"

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            return cursor.rowcount > 0

    def delete_zone(self, zone_id: int, user_id: str = None) -> bool:
        """Delete a zone (and all its microzones via FK cascade)."""
        if user_id:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "DELETE FROM zones WHERE id = ? AND user_id = ?",
                    (zone_id, user_id)
                )
                return cursor.rowcount > 0
        else:
            self.execute("DELETE FROM zones WHERE id = ?", (zone_id,))
            return True

    def update_microzones_visibility(
        self,
        user_id: str,
        is_visible: bool,
        zone_ids: Optional[List[int]] = None,
    ) -> int:
        """Bulk update visibility for a user's microzones."""
        params: List[Any] = [int(is_visible)]
        query = "UPDATE microzones SET is_visible = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?"
        params.append(user_id)

        if zone_ids:
            placeholders = ",".join("?" for _ in zone_ids)
            query += f" AND zone_id IN ({placeholders})"
            params.extend(zone_ids)

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            return cursor.rowcount

    def get_microzones(
        self,
        zone_id: Optional[int] = None,
        user_id: str = None
    ) -> List[Dict[str, Any]]:
        """Get microzones, optionally filtered by zone and user."""
        conditions = []
        params = []
        if zone_id is not None:
            conditions.append("zone_id = ?")
            params.append(zone_id)
        if user_id is not None:
            conditions.append("user_id = ?")
            params.append(user_id)

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = self.execute(
            f"SELECT * FROM microzones {where_clause} ORDER BY created_at DESC",
            tuple(params)
        )
        return [dict(row) for row in rows]

    def get_microzone(self, microzone_id: int, user_id: str = None) -> Optional[Dict[str, Any]]:
        """Get a single microzone by ID."""
        if user_id:
            row = self.execute_one(
                "SELECT * FROM microzones WHERE id = ? AND user_id = ?",
                (microzone_id, user_id)
            )
        else:
            row = self.execute_one("SELECT * FROM microzones WHERE id = ?", (microzone_id,))
        return dict(row) if row else None

    def create_microzone(
        self,
        zone_id: int,
        geojson: Dict[str, Any],
        user_id: str = None,
        name: str = None,
        description: str = None,
        microzone_type: str = "polygon",
        area_sqm: float = None,
        centroid_lat: float = None,
        centroid_lng: float = None,
        color: str = "#3388ff",
        tags: List[str] = None
    ) -> int:
        """Create a microzone inside a parent zone."""
        return self.execute_insert("""
            INSERT INTO microzones
            (zone_id, user_id, name, description, geojson, microzone_type,
             area_sqm, centroid_lat, centroid_lng, color, tags)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            zone_id,
            user_id,
            name,
            description,
            json.dumps(geojson),
            microzone_type,
            area_sqm,
            centroid_lat,
            centroid_lng,
            color,
            json.dumps(tags or [])
        ))

    def update_microzone(
        self,
        microzone_id: int,
        user_id: str,
        name: str = None,
        description: str = None,
        color: str = None,
        geojson: Dict[str, Any] = None,
        is_visible: bool = None,
        tags: List[str] = None,
        area_sqm: float = None,
        centroid_lat: float = None,
        centroid_lng: float = None
    ) -> bool:
        """Update a microzone. Returns True if updated, False if not found."""
        updates = []
        params = []

        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if description is not None:
            updates.append("description = ?")
            params.append(description)
        if color is not None:
            updates.append("color = ?")
            params.append(color)
        if geojson is not None:
            updates.append("geojson = ?")
            params.append(json.dumps(geojson))
        if is_visible is not None:
            updates.append("is_visible = ?")
            params.append(int(is_visible))
        if tags is not None:
            updates.append("tags = ?")
            params.append(json.dumps(tags))
        if area_sqm is not None:
            updates.append("area_sqm = ?")
            params.append(area_sqm)
        if centroid_lat is not None:
            updates.append("centroid_lat = ?")
            params.append(centroid_lat)
        if centroid_lng is not None:
            updates.append("centroid_lng = ?")
            params.append(centroid_lng)

        if not updates:
            return False

        updates.append("updated_at = CURRENT_TIMESTAMP")
        params.extend([microzone_id, user_id])
        query = f"UPDATE microzones SET {', '.join(updates)} WHERE id = ? AND user_id = ?"

        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, tuple(params))
            return cursor.rowcount > 0

    def delete_microzone(self, microzone_id: int, user_id: str = None) -> bool:
        """Delete a microzone."""
        if user_id:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "DELETE FROM microzones WHERE id = ? AND user_id = ?",
                    (microzone_id, user_id)
                )
                return cursor.rowcount > 0
        else:
            self.execute("DELETE FROM microzones WHERE id = ?", (microzone_id,))
            return True

    # -------------------------------------------------------------------------
    # Cadastral Query Cache
    # -------------------------------------------------------------------------

    def log_cadastral_query(
        self,
        query_params: Dict[str, Any],
        result_count: int = None,
        user_id: str = None
    ) -> int:
        """Log a cadastral query for history/analytics."""
        return self.execute_insert("""
            INSERT INTO cadastral_queries (user_id, query_params, result_count)
            VALUES (?, ?, ?)
        """, (user_id, json.dumps(query_params), result_count))

    def get_recent_queries(self, user_id: str = None, limit: int = 10) -> List[Dict[str, Any]]:
        """Get recent cadastral queries."""
        if user_id:
            rows = self.execute("""
                SELECT * FROM cadastral_queries
                WHERE user_id = ?
                ORDER BY executed_at DESC LIMIT ?
            """, (user_id, limit))
        else:
            rows = self.execute("""
                SELECT * FROM cadastral_queries
                ORDER BY executed_at DESC LIMIT ?
            """, (limit,))
        return [dict(row) for row in rows]

    # -------------------------------------------------------------------------
    # Cadastral File Cache
    # -------------------------------------------------------------------------

    def cache_cadastral_file(
        self,
        s3_key: str,
        file_type: str = None,
        regione: str = None,
        provincia: str = None,
        comune: str = None,
        file_size: int = None,
        is_available: bool = True
    ) -> None:
        """Cache cadastral file metadata."""
        expires_at = (datetime.now() + timedelta(hours=db_settings.cache_expiry_hours)).isoformat()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO cadastral_cache
                (s3_key, file_type, regione, provincia, comune, file_size, is_available, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(s3_key) DO UPDATE SET
                    file_type = excluded.file_type,
                    regione = excluded.regione,
                    provincia = excluded.provincia,
                    comune = excluded.comune,
                    file_size = excluded.file_size,
                    is_available = excluded.is_available,
                    cached_at = CURRENT_TIMESTAMP,
                    expires_at = excluded.expires_at
            """, (s3_key, file_type, regione, provincia, comune, file_size, int(is_available), expires_at))

    def get_cached_files(
        self,
        regione: str = None,
        provincia: str = None,
        comune: str = None,
        file_type: str = None
    ) -> List[Dict[str, Any]]:
        """Get cached cadastral files with optional filtering."""
        conditions = ["expires_at > datetime('now')"]
        params = []

        if regione:
            conditions.append("regione = ?")
            params.append(regione)
        if provincia:
            conditions.append("provincia = ?")
            params.append(provincia)
        if comune:
            conditions.append("comune = ?")
            params.append(comune)
        if file_type:
            conditions.append("file_type = ?")
            params.append(file_type)

        query = f"SELECT * FROM cadastral_cache WHERE {' AND '.join(conditions)}"
        rows = self.execute(query, tuple(params))
        return [dict(row) for row in rows]

    def is_file_cached(self, s3_key: str) -> bool:
        """Check if a file is in the cache and not expired."""
        row = self.execute_one("""
            SELECT is_available FROM cadastral_cache
            WHERE s3_key = ? AND expires_at > datetime('now')
        """, (s3_key,))
        return row is not None and row["is_available"]

    def clear_expired_cache(self) -> int:
        """Remove expired cache entries."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM cadastral_cache WHERE expires_at <= datetime('now')")
            return cursor.rowcount

    # -------------------------------------------------------------------------
    # App Settings
    # -------------------------------------------------------------------------

    def get_setting(self, key: str, default: str = None) -> Optional[str]:
        """Get an app setting value."""
        row = self.execute_one("SELECT value FROM app_settings WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str, description: str = None) -> None:
        """Set an app setting value."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO app_settings (key, value, description, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    description = COALESCE(excluded.description, app_settings.description),
                    updated_at = CURRENT_TIMESTAMP
            """, (key, value, description))

    def get_all_settings(self) -> Dict[str, str]:
        """Get all app settings as a dictionary."""
        rows = self.execute("SELECT key, value FROM app_settings")
        return {row["key"]: row["value"] for row in rows}


# Global database instance (lazy initialized)
_sqlite_db: Optional[SQLiteDatabase] = None
_sqlite_db_lock = threading.Lock()


def get_sqlite_db() -> SQLiteDatabase:
    """Get the global SQLite database instance."""
    global _sqlite_db
    with _sqlite_db_lock:
        if _sqlite_db is None:
            _sqlite_db = SQLiteDatabase()
        return _sqlite_db


def is_sqlite_available() -> bool:
    """Check if SQLite database is available and accessible."""
    try:
        db = get_sqlite_db()
        db.execute("SELECT 1")
        return True
    except Exception as e:
        logger.error(f"SQLite database not available: {e}")
        return False
