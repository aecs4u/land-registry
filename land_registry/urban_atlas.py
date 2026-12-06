"""Urban Atlas 2021 parcel summaries and explicit regional-store importer.

CLMS distributes Urban Atlas as per-FUA vector packages. The web request path
reads only from the indexed ``urban_atlas`` source database; it never downloads
large FGB packages on demand. Operators provision those packages separately
and run this module's importer after obtaining them from CLMS.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

log = logging.getLogger(__name__)

SOURCE_NAME = "Copernicus Land Monitoring Service — Urban Atlas 2021"
SOURCE_URL = "https://land.copernicus.eu/en/products/urban-atlas/urban-atlas-2021"
TERMS_URL = "https://land.copernicus.eu/en/data-policy"
DATASET_VERSION = "Urban Atlas Land Cover/Land Use V1"
REFERENCE_YEAR = 2021
DOI = "10.2909/05ae1ee1-e550-4e66-b74d-4926322d981a"
DATABASE_SLUG = "urban_atlas"
TABLE_NAME = "urban_atlas_2021"
PROVENANCE_TABLE = "urban_atlas_2021_provenance"
MAX_GEOMETRY_VERTICES = 5000
QUERY_TIMEOUT_MS = 8000
IMPORT_BATCH_SIZE = 750

_DB_ENV_KEYS = (
    "AECS4U_SOURCE_URBAN_ATLAS_DATABASE_URL",
    "AECS4U_STATS_URBAN_ATLAS_DATABASE_URL",
    "AECS4U_POSTGRES_DATABASE_URL",
    "AECS4U_STATS_DATABASE_URL",
    "STATS_POSTGRES_DSN",
    "AECS4U_STATS_POSTGRES_DSN",
)


def _unavailable(reason: str) -> dict[str, Any]:
    return {
        "status": "unavailable",
        "available": False,
        "reference_year": REFERENCE_YEAR,
        "dataset_version": DATASET_VERSION,
        "scope": "Selected Functional Urban Areas only",
        "spatial_resolution": "0.25 ha urban and 1 ha rural minimum mapping units; EPSG:3035",
        "source": SOURCE_NAME,
        "source_url": SOURCE_URL,
        "terms_url": TERMS_URL,
        "citation": f"Urban Atlas Land Cover/Land Use 2021; DOI {DOI}",
        "reuse_terms": (
            "Copernicus Land Monitoring Service products are full, open and free. Attribute the source and DOI, "
            "state modifications, and do not imply European Union endorsement."
        ),
        "attribution": (
            "Generated using European Union's Copernicus Land Monitoring Service information; "
            f"Urban Atlas Land Cover/Land Use 2021, DOI {DOI}."
        ),
        "reason": reason,
    }


def _source_database_configured() -> bool:
    return any(os.getenv(name, "").strip() for name in _DB_ENV_KEYS)


def _normalise_geometry(geometry: Any) -> str:
    if not isinstance(geometry, dict) or geometry.get("type") not in {"Polygon", "MultiPolygon"}:
        raise ValueError("unsupported_geometry_type")
    coordinates = geometry.get("coordinates")
    if not isinstance(coordinates, list):
        raise ValueError("invalid_geometry")
    count = 0

    def visit(value: Any) -> None:
        nonlocal count
        if not isinstance(value, list):
            raise ValueError("invalid_geometry")
        if len(value) >= 2 and all(
            isinstance(item, (int, float)) and not isinstance(item, bool)
            for item in value[:2]
        ):
            longitude, latitude = float(value[0]), float(value[1])
            if (
                not math.isfinite(longitude)
                or not math.isfinite(latitude)
                or not -180 <= longitude <= 180
                or not -90 <= latitude <= 90
            ):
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
    return json.dumps(
        {"type": geometry["type"], "coordinates": coordinates},
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def urban_atlas_for_geometry(geometry: dict[str, Any] | None) -> dict[str, Any]:
    """Return area-weighted CLMS class shares, or an explicit unavailable state."""
    if not isinstance(geometry, dict):
        return _unavailable("parcel_geometry_unavailable")
    try:
        geometry_json = _normalise_geometry(geometry)
    except (TypeError, ValueError):
        return _unavailable("parcel_geometry_invalid_or_too_complex")
    if not _source_database_configured():
        return _unavailable("source_not_provisioned")

    connection = None
    try:
        from aecs4u_stats._source_postgres import connect_source_database

        connection = connect_source_database(DATABASE_SLUG, timeout=2)
        connection.set_session(readonly=True, autocommit=True)
        with connection.cursor() as cursor:
            cursor.execute(f"SET statement_timeout = '{QUERY_TIMEOUT_MS}ms'")
            cursor.execute(
                "SELECT ST_IsValid(ST_Transform(ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326), 3035))",
                (geometry_json,),
            )
            if not cursor.fetchone()[0]:
                return _unavailable("parcel_geometry_invalid_or_too_complex")
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'public' AND table_name = %s",
                (TABLE_NAME,),
            )
            columns = {str(row[0]).casefold() for row in cursor.fetchall()}
            required = {"fua_code", "code_2021", "class_2021", "geom"}
            if not required.issubset(columns):
                return _unavailable("source_not_provisioned")
            cursor.execute(
                f"SELECT source_version, row_count, imported_at "
                f"FROM public.{PROVENANCE_TABLE} ORDER BY imported_at DESC LIMIT 1"
            )
            provenance = cursor.fetchone()
            if not provenance or int(provenance[1] or 0) <= 0:
                return _unavailable("source_not_provisioned")
            source_version = str(provenance[0] or DATASET_VERSION)
            if "2021" not in source_version:
                return _unavailable("source_version_unsupported")

            cursor.execute(
                f"""WITH parcel AS (
                         SELECT ST_Transform(
                                  ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326), 3035
                                ) AS geom
                       ), clipped AS (
                         SELECT u.fua_code, u.code_2021, u.class_2021,
                                ST_Area(ST_Intersection(u.geom, p.geom)) AS area_sqm,
                                ST_Area(p.geom) AS parcel_area_sqm
                         FROM public.{TABLE_NAME} AS u CROSS JOIN parcel AS p
                         WHERE u.geom && p.geom
                           AND ST_Intersects(u.geom, p.geom)
                       )
                       SELECT fua_code, code_2021, class_2021,
                              SUM(area_sqm) AS area_sqm,
                              MAX(parcel_area_sqm) AS parcel_area_sqm
                       FROM clipped
                       WHERE area_sqm > 0
                       GROUP BY fua_code, code_2021, class_2021
                       ORDER BY area_sqm DESC""",
                (geometry_json,),
            )
            raw_rows = cursor.fetchall()
            if not raw_rows:
                return {
                    **_unavailable("no_mapped_urban_atlas_polygon_intersects_parcel"),
                    "status": "no_mapped_intersection",
                }

        parcel_area = max(float(row[4] or 0) for row in raw_rows)
        if not math.isfinite(parcel_area) or parcel_area <= 0:
            return _unavailable("parcel_area_unavailable")
        distribution = []
        for fua_code, class_code, class_name, area_value, _ in raw_rows:
            area_sqm = float(area_value or 0)
            if not math.isfinite(area_sqm) or area_sqm <= 0:
                continue
            distribution.append({
                "fua_code": str(fua_code),
                "class_code": str(class_code),
                "class_name": str(class_name),
                "area_sqm": round(area_sqm, 2),
                "share_of_parcel_pct": round(100 * area_sqm / parcel_area, 2),
            })
        mapped_area = sum(item["area_sqm"] for item in distribution)
        coverage_pct = min(100.0, 100 * mapped_area / parcel_area)
        return {
            **_unavailable(""),
            "status": "available",
            "available": True,
            "reason": None,
            "dataset_version": source_version,
            "imported_at": provenance[2].isoformat() if hasattr(provenance[2], "isoformat") else provenance[2],
            "match_method": "area_weighted_polygon_intersection_epsg3035",
            "parcel_area_sqm": round(parcel_area, 2),
            "mapped_area_sqm": round(mapped_area, 2),
            "coverage_pct": round(coverage_pct, 2),
            "coverage": "full" if coverage_pct >= 99 else "partial",
            "fua_codes": sorted({item["fua_code"] for item in distribution}),
            "distribution": distribution,
        }
    except Exception as exc:  # noqa: BLE001 - optional source must not break other sections
        log.info("Urban Atlas parcel lookup unavailable (%s)", type(exc).__name__)
        return _unavailable("source_temporarily_unavailable")
    finally:
        if connection is not None:
            connection.close()


def _quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _file_manifest(path: Path) -> dict[str, Any]:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "name": path.name,
        "size_bytes": path.stat().st_size,
        "sha256": digest.hexdigest(),
    }


def import_urban_atlas_2021(source_dir: Path | str, *, replace: bool = False) -> dict[str, Any]:
    """Atomically replace the source database from downloaded Italian FGB files.

    CLMS downloads are not fetched here. This command accepts a directory of
    official per-FUA FlatGeobuf files and imports only features with country
    code ``IT``. Replacing an existing import requires an explicit flag.
    """
    root = Path(source_dir).expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Urban Atlas source directory does not exist: {root}")
    files = sorted(root.rglob("*.fgb"))
    if not files:
        raise FileNotFoundError(f"No Urban Atlas FlatGeobuf files found in {root}")

    try:
        import duckdb
        import psycopg2
        from psycopg2.extras import execute_values
        from aecs4u_stats._source_postgres import connect_source_database
    except ImportError as exc:
        raise RuntimeError("Urban Atlas import requires duckdb, psycopg2 and aecs4u-stats web extras") from exc

    source_files = [_file_manifest(path) for path in files]
    db = connect_source_database(DATABASE_SLUG, timeout=4)
    source = duckdb.connect(":memory:")
    row_count = 0
    file_count = 0
    fuas: set[str] = set()
    stage = f"{TABLE_NAME}_stage_{uuid4().hex[:8]}"
    try:
        source.execute("INSTALL spatial; LOAD spatial;")
        with db.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'postgis'")
            if cursor.fetchone() is None:
                raise RuntimeError("The urban_atlas source database must have PostGIS installed")
            cursor.execute("SELECT to_regclass(%s)", (f"public.{TABLE_NAME}",))
            exists = cursor.fetchone()[0] is not None
            if exists and not replace:
                raise RuntimeError("Urban Atlas is already imported; pass replace=True to replace it")
            db.autocommit = False
            cursor.execute(f"DROP TABLE IF EXISTS public.{stage}")
            cursor.execute(
                f"""CREATE TABLE public.{stage} (
                    feature_id TEXT PRIMARY KEY,
                    country CHAR(2) NOT NULL,
                    fua_code VARCHAR(7) NOT NULL,
                    fua_name TEXT,
                    code_2021 VARCHAR(5) NOT NULL,
                    class_2021 TEXT NOT NULL,
                    prod_date VARCHAR(7),
                    area_sqm DOUBLE PRECISION,
                    source_version TEXT NOT NULL,
                    geom geometry(Geometry, 3035) NOT NULL
                )"""
            )

        for path in files:
            description = source.execute(
                "DESCRIBE SELECT * FROM ST_Read(?)", [str(path)]
            ).fetchall()
            fields = {str(row[0]).casefold(): str(row[0]) for row in description}
            geometry_name = next(
                (str(row[0]) for row in description if "GEOMETRY" in str(row[1]).upper()),
                None,
            )
            required_fields = {"fua_code", "code_2021", "class_2021", "identifier"}
            if geometry_name is None or not required_fields.issubset(fields):
                raise ValueError(f"Urban Atlas file has an unsupported schema: {path.name}")
            if "country" not in fields:
                raise ValueError(f"Urban Atlas file is missing country code: {path.name}")
            selected = {
                name: _quote_identifier(fields[name])
                for name in ("country", "fua_code", "fua_name", "code_2021", "class_2021", "identifier", "prod_date", "area")
                if name in fields
            }
            geom_sql = _quote_identifier(geometry_name)
            srids = source.execute(
                f"SELECT DISTINCT ST_SRID({geom_sql}) FROM ST_Read(?) WHERE {geom_sql} IS NOT NULL LIMIT 2",
                [str(path)],
            ).fetchall()
            if any(int(row[0] or 0) != 3035 for row in srids):
                raise ValueError(f"Urban Atlas file is not in EPSG:3035: {path.name}")
            optional = lambda name: selected.get(name, "NULL")
            sql = (
                "SELECT "
                f"{selected['country']}, {selected['fua_code']}, {optional('fua_name')}, "
                f"{selected['code_2021']}, {selected['class_2021']}, {selected['identifier']}, "
                f"{optional('prod_date')}, {optional('area')}, ST_AsWKB({geom_sql}) "
                f"FROM ST_Read(?) WHERE upper({selected['country']}) = 'IT' "
                f"AND {selected['fua_code']} IS NOT NULL AND {selected['code_2021']} IS NOT NULL "
                f"AND {selected['class_2021']} IS NOT NULL AND {selected['identifier']} IS NOT NULL "
                f"AND {geom_sql} IS NOT NULL AND ST_IsValid({geom_sql})"
            )
            cursor = source.execute(sql, [str(path)])
            while rows := cursor.fetchmany(IMPORT_BATCH_SIZE):
                converted = []
                for country, fua_code, fua_name, code, class_name, identifier, prod_date, area, wkb in rows:
                    country_code = str(country or "").upper()
                    if country_code != "IT" or not wkb:
                        continue
                    fua = str(fua_code)
                    feature_id = f"{fua}:{identifier}"
                    converted.append((
                        feature_id,
                        country_code,
                        fua,
                        str(fua_name) if fua_name is not None else None,
                        str(code),
                        str(class_name),
                        str(prod_date) if prod_date is not None else None,
                        float(area) if area is not None and math.isfinite(float(area)) else None,
                        DATASET_VERSION,
                        bytes(wkb),
                    ))
                    fuas.add(fua)
                if converted:
                    with db.cursor() as target:
                        execute_values(
                            target,
                            f"""INSERT INTO public.{stage}
                                (feature_id, country, fua_code, fua_name, code_2021,
                                 class_2021, prod_date, area_sqm, source_version, geom)
                                VALUES %s""",
                            converted,
                            template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,ST_GeomFromWKB(%s,3035))",
                            page_size=IMPORT_BATCH_SIZE,
                        )
                    row_count += len(converted)
            file_count += 1

        if row_count <= 0 or not fuas:
            raise RuntimeError("No valid Italian Urban Atlas features were imported")
        with db.cursor() as cursor:
            cursor.execute(f"CREATE INDEX {stage}_geom_gist ON public.{stage} USING GIST (geom)")
            cursor.execute(f"CREATE INDEX {stage}_fua_idx ON public.{stage} (fua_code)")
            cursor.execute(f"ANALYZE public.{stage}")
            cursor.execute(f"DROP TABLE IF EXISTS public.{TABLE_NAME}")
            cursor.execute(f"ALTER TABLE public.{stage} RENAME TO {TABLE_NAME}")
            cursor.execute(
                f"""CREATE TABLE IF NOT EXISTS public.{PROVENANCE_TABLE} (
                    source_version TEXT NOT NULL,
                    reference_year INTEGER NOT NULL,
                    imported_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    row_count BIGINT NOT NULL,
                    fua_count INTEGER NOT NULL,
                    source_file_count INTEGER NOT NULL,
                    doi TEXT NOT NULL,
                    source_files JSONB NOT NULL DEFAULT '[]'::jsonb
                )"""
            )
            cursor.execute(
                f"ALTER TABLE public.{PROVENANCE_TABLE} "
                "ADD COLUMN IF NOT EXISTS source_files JSONB NOT NULL DEFAULT '[]'::jsonb"
            )
            cursor.execute(f"DELETE FROM public.{PROVENANCE_TABLE}")
            cursor.execute(
                f"""INSERT INTO public.{PROVENANCE_TABLE}
                    (source_version, reference_year, row_count, fua_count,
                     source_file_count, doi, source_files)
                    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)""",
                (
                    DATASET_VERSION,
                    REFERENCE_YEAR,
                    row_count,
                    len(fuas),
                    file_count,
                    DOI,
                    json.dumps(source_files, sort_keys=True),
                ),
            )
        db.commit()
        return {
            "source_version": DATASET_VERSION,
            "row_count": row_count,
            "fua_count": len(fuas),
            "source_file_count": file_count,
            "source_files": source_files,
        }
    except Exception:
        db.rollback()
        raise
    finally:
        source.close()
        db.close()


def _main() -> None:
    parser = argparse.ArgumentParser(description="Import CLMS Urban Atlas 2021 Italian FUA FlatGeobuf files")
    parser.add_argument("source_dir", type=Path, help="directory containing official per-FUA .fgb files")
    parser.add_argument("--replace", action="store_true", help="atomically replace an existing Urban Atlas import")
    args = parser.parse_args()
    print(json.dumps(import_urban_atlas_2021(args.source_dir, replace=args.replace), indent=2))


if __name__ == "__main__":
    _main()


__all__ = ["import_urban_atlas_2021", "urban_atlas_for_geometry"]
