"""Authenticated archive API for generated parcel documents."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import math
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field

from land_registry import parcel_dossier
from land_registry.documents.registry import (
    DOCUMENT_ARCHIVE_DISABLED_REASON,
    DOCUMENT_ARCHIVE_ENABLED,
    DOCUMENT_TYPES,
    get_document_type,
    missing_input_message,
    missing_inputs,
)
from land_registry.i18n import detect_locale
from land_registry.routers.auth import get_current_user

log = logging.getLogger(__name__)
router = APIRouter()

_RENDERER_VERSION = "parcel-documents-v1"
_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "documents" / "parcel_dossier.typ"
try:
    _TEMPLATE_VERSION = hashlib.sha256(_TEMPLATE_PATH.read_bytes()).hexdigest()[:20]
except OSError:
    _TEMPLATE_VERSION = "unknown"


class DocumentGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inputs: dict[str, Any] = Field(default_factory=dict)
    feature_id: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat() if value.tzinfo else value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


def _snapshot_document_sections(variables: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep the printable key/value figures that were actually rendered.

    Images, notes and source-register prose are deliberately excluded. The
    bounded snapshot is for archive comparison in the parcel panel; it is not
    a substitute for the immutable PDF or a promise that source data can be
    recomputed later.
    """
    snapshots: list[dict[str, Any]] = []
    remaining_figures = 120
    sections = variables.get("sections")
    if not isinstance(sections, list):
        return snapshots
    for section in sections[:24]:
        if not isinstance(section, dict):
            continue
        section_id = section.get("id")
        if not isinstance(section_id, str) or not section_id:
            continue
        figures: list[dict[str, str]] = []
        blocks = section.get("blocks")
        if isinstance(blocks, list):
            for block in blocks:
                if not isinstance(block, dict) or block.get("type") != "kv":
                    continue
                rows = block.get("rows")
                if not isinstance(rows, list):
                    continue
                for row in rows[:min(24, remaining_figures)]:
                    if not isinstance(row, (list, tuple)) or len(row) < 2:
                        continue
                    label, value = row[0], row[1]
                    if label in (None, "") or value in (None, ""):
                        continue
                    if not isinstance(label, (str, int, float)) or not isinstance(value, (str, int, float)):
                        continue
                    figures.append({"label": str(label)[:120], "value": str(value)[:256]})
                    remaining_figures -= 1
                    if not remaining_figures:
                        break
                if not remaining_figures:
                    break
        if figures:
            snapshots.append({
                "id": section_id[:80],
                "title": str(section.get("title") or section_id)[:160],
                "figures": figures,
            })
        if not remaining_figures:
            break
    return snapshots


def _archive_response(row: Any) -> dict[str, Any]:
    result = dict(row)
    for key in ("inputs", "snapshot", "dataset_versions", "calculation_versions", "source_dates"):
        value = result.get(key)
        if isinstance(value, str):
            try:
                result[key] = json.loads(value)
            except json.JSONDecodeError:
                result[key] = {}
    for key in ("created_at", "updated_at", "expires_at"):
        if isinstance(result.get(key), datetime):
            timestamp = result[key]
            timestamp = timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp
            result[key] = timestamp.astimezone(UTC).isoformat()
    result.pop("owner_user_id", None)
    result.pop("storage_key", None)
    result.pop("canonical_document_id", None)
    result.pop("idempotency_key", None)
    result.pop("delete_requested", None)
    return result


def _db():
    from land_registry.routers.api import _saved_parcels_use_postgres
    from land_registry.database import get_async_db

    if not _saved_parcels_use_postgres():
        raise HTTPException(
            status_code=503,
            detail="Generated document archive requires the configured PostgreSQL document store",
        )
    return get_async_db()


def _localized(locale: str, english: str, italian: str) -> str:
    return english if locale.lower().startswith("en") else italian


async def _owned_archive_row(document_id: int, owner_user_id: str) -> Any:
    db = _db()
    from land_registry.parcel_retention import purge_expired_document_archives

    await purge_expired_document_archives(owner_user_id=owner_user_id)
    return await db.fetchrow(
        """SELECT * FROM parcel_document_archives
           WHERE id = $1 AND owner_user_id = $2 AND status = 'ready'
             AND delete_requested IS FALSE AND expires_at > CURRENT_TIMESTAMP""",
        document_id,
        owner_user_id,
    )


def _export_manifest(row: Any) -> dict[str, Any]:
    """Build the user-facing export manifest from the immutable archive row."""
    versions = row.get("dataset_versions") or {}
    if isinstance(versions, str):
        try:
            versions = json.loads(versions)
        except json.JSONDecodeError:
            versions = {}
    versions = versions if isinstance(versions, dict) else {}

    version_rows = row.get("inputs") or {}
    if isinstance(version_rows, str):
        try:
            version_rows = json.loads(version_rows)
        except json.JSONDecodeError:
            version_rows = {}
    inputs = version_rows if isinstance(version_rows, dict) else {}

    source_dates = row.get("source_dates") or {}
    if isinstance(source_dates, str):
        try:
            source_dates = json.loads(source_dates)
        except json.JSONDecodeError:
            source_dates = {}
    source_dates = source_dates if isinstance(source_dates, dict) else {}
    calculation_versions = row.get("calculation_versions") or {}
    if isinstance(calculation_versions, str):
        try:
            calculation_versions = json.loads(calculation_versions)
        except json.JSONDecodeError:
            calculation_versions = {}
    calculation_versions = calculation_versions if isinstance(calculation_versions, dict) else {}

    created_at = row.get("created_at")
    generated_at = (
        (created_at.replace(tzinfo=UTC) if created_at.tzinfo is None else created_at).astimezone(UTC).isoformat()
        if isinstance(created_at, datetime)
        else str(created_at or "")
    )
    expires_at = row.get("expires_at")
    expires_at = (
        (expires_at.replace(tzinfo=UTC) if expires_at.tzinfo is None else expires_at).astimezone(UTC).isoformat()
        if isinstance(expires_at, datetime)
        else str(expires_at or "")
    )
    return {
        "schema_version": "parcel-document-export-v1",
        "generated_at": generated_at,
        "expires_at": expires_at,
        "parcel_reference": str(row.get("parcel_reference") or ""),
        "document_type": str(row.get("document_type") or ""),
        "included_inputs": _jsonable(inputs),
        "source_dates": source_dates,
        "calculation_versions": {
            "renderer": str(row.get("renderer_version") or ""),
            "template_sha256_prefix": str(row.get("template_version") or ""),
            "algorithms": _jsonable(calculation_versions),
            "source_datasets": _jsonable(versions),
        },
        "pdf_sha256": str(row.get("content_sha256") or ""),
    }


def _snapshot_source_dates(versions: dict[str, Any]) -> dict[str, dict[str, str]]:
    date_fields = {
        "as_of", "as_of_date", "data_date", "dataset_date", "fetched_at",
        "fetched_on", "issued_at", "issue_time", "observed_at",
        "publication_date", "published_at", "retrieval_date", "retrieved_at",
        "source_date", "source_timestamp", "updated_at", "valid_for",
    }
    result: dict[str, dict[str, str]] = {}
    for source, value in versions.items():
        found: dict[str, str] = {}

        def visit(item: Any, prefix: str = "") -> None:
            if not isinstance(item, dict) or len(found) >= 32:
                return
            for key, child in item.items():
                name = str(key)
                path = f"{prefix}.{name}" if prefix else name
                if name.casefold() in date_fields and child not in (None, "") and isinstance(
                    child, (str, int, float, datetime)
                ):
                    found[path[:160]] = str(_jsonable(child))[:160]
                elif isinstance(child, dict):
                    visit(child, path)

        visit(value)
        if found:
            result[str(source)[:120]] = found
    return result


def _snapshot_calculation_versions(versions: dict[str, Any]) -> dict[str, str]:
    version_fields = {
        "algorithm_version", "calculation_version", "calculator_version",
        "formula_version", "model_version",
    }
    result: dict[str, str] = {}
    for source, value in versions.items():
        def visit(item: Any, prefix: str = "") -> None:
            if not isinstance(item, dict) or len(result) >= 64:
                return
            for key, child in item.items():
                name = str(key)
                path = f"{prefix}.{name}" if prefix else name
                if name.casefold() in version_fields and child not in (None, "") and isinstance(
                    child, (str, int, float)
                ):
                    result[f"{str(source)[:80]}.{path[:120]}"] = str(child)[:160]
                elif isinstance(child, dict):
                    visit(child, path)

        visit(value)
    return result


@router.get("/documents/types")
async def list_document_types(request: Request):
    """List registered reports and the inputs needed to build each one."""
    locale = detect_locale(request)
    language = "en" if locale.lower().startswith("en") else "it"
    return {
        "types": [item.as_dict(locale) for item in DOCUMENT_TYPES],
        "archive_enabled": DOCUMENT_ARCHIVE_ENABLED,
        "archive_availability_reason": DOCUMENT_ARCHIVE_DISABLED_REASON[language]
        if not DOCUMENT_ARCHIVE_ENABLED else None,
    }


@router.post(
    "/documents/{type}/{reference}",
    responses={401: {"description": "Authentication required"}, 404: {"description": "Unknown document or parcel"}, 422: {"description": "Missing or invalid inputs"}},
)
async def generate_document(
    type: str,
    reference: str,
    request: Request,
    body: DocumentGenerationRequest,
    idempotency_header: str | None = Header(default=None, alias="Idempotency-Key"),
    user=Depends(get_current_user),
):
    locale = detect_locale(request)
    spec = get_document_type(type)
    if spec is None:
        raise HTTPException(status_code=404, detail=_localized(locale, "Unknown parcel document type", "Tipo di documento particella sconosciuto"))
    if not spec.available:
        raise HTTPException(
            status_code=409,
            detail=spec.availability_reason_en if locale.startswith("en") else spec.availability_reason_it,
        )
    inputs = dict(body.inputs)
    missing = missing_inputs(type, inputs)
    if missing:
        raise HTTPException(status_code=422, detail=missing_input_message(type, missing, locale))
    if type == "stima-valore":
        try:
            inputs["surface_sqm"] = float(inputs["surface_sqm"])
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail=missing_input_message(type, ["surface_sqm"], locale))
        if not math.isfinite(inputs["surface_sqm"]) or not 0 < inputs["surface_sqm"] <= 10_000_000:
            raise HTTPException(status_code=422, detail=missing_input_message(type, ["surface_sqm"], locale))
        accessory_areas: dict[str, float] = {}
        for key in ("balcony_sqm", "terrace_sqm", "garden_sqm", "cellar_sqm", "attic_sqm"):
            if inputs.get(key) in (None, ""):
                continue
            try:
                area_value = float(inputs[key])
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=_localized(locale, f"{key} must be a non-negative number", f"{key} deve essere un numero non negativo"))
            if not math.isfinite(area_value) or area_value < 0 or area_value > 100_000:
                raise HTTPException(status_code=422, detail=_localized(locale, f"{key} must be between 0 and 100000", f"{key} deve essere compreso tra 0 e 100000"))
            accessory_areas[key] = area_value
        recorded_only: dict[str, Any] = {}
        if inputs.get("floor") not in (None, ""):
            try:
                floor = float(inputs["floor"])
            except (TypeError, ValueError):
                raise HTTPException(status_code=422, detail=_localized(locale, "floor must be an integer", "Il piano deve essere un numero intero"))
            if not math.isfinite(floor) or not floor.is_integer() or floor < -20 or floor > 250:
                raise HTTPException(status_code=422, detail=_localized(locale, "floor must be an integer between -20 and 250", "Il piano deve essere un numero intero tra -20 e 250"))
            recorded_only["floor"] = int(floor)
        lift = inputs.get("lift")
        if lift not in (None, "", "yes", "no"):
            raise HTTPException(status_code=422, detail=_localized(locale, "lift must be yes or no", "L'ascensore deve essere indicato come sì o no"))
        if lift:
            recorded_only["lift"] = lift

    if not DOCUMENT_ARCHIVE_ENABLED:
        language = "en" if locale.lower().startswith("en") else "it"
        raise HTTPException(
            status_code=503,
            detail=DOCUMENT_ARCHIVE_DISABLED_REASON[language],
        )

    user_id = str(getattr(user, "id", "") or "")
    if not user_id:
        raise HTTPException(status_code=401, detail=_localized(locale, "Authentication required", "Autenticazione richiesta"))
    idempotency_key = (idempotency_header or body.idempotency_key or "").strip()
    if not idempotency_key or len(idempotency_key) > 128:
        raise HTTPException(
            status_code=422,
            detail=_localized(
                locale,
                "Provide an Idempotency-Key of 1 to 128 characters so retries refer to the same document request",
                "Indica una chiave Idempotency-Key da 1 a 128 caratteri per associare i tentativi alla stessa richiesta",
            ),
        )
    db = _db()
    from land_registry.parcel_retention import purge_expired_document_archives

    await purge_expired_document_archives(owner_user_id=user_id)
    report_id = parcel_dossier.new_report_id()
    reservation = await db.fetchrow(
        """
        INSERT INTO parcel_document_archives
            (owner_user_id, parcel_reference, document_type, title, inputs,
             report_id, renderer_version, template_version, status, idempotency_key,
             expires_at)
        VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, 'pending', $9,
                CURRENT_TIMESTAMP + INTERVAL '30 days')
        ON CONFLICT (owner_user_id, idempotency_key) DO NOTHING
        RETURNING *
        """,
        user_id,
        reference,
        type,
        spec.title_en if locale == "en" else spec.title_it,
        json.dumps(_jsonable(inputs)),
        report_id,
        _RENDERER_VERSION,
        _TEMPLATE_VERSION,
        idempotency_key,
    )
    if reservation is None:
        reservation = await db.fetchrow(
            "SELECT * FROM parcel_document_archives WHERE owner_user_id = $1 AND idempotency_key = $2",
            user_id,
            idempotency_key,
        )
        stored_inputs = reservation.get("inputs") if reservation else None
        if isinstance(stored_inputs, str):
            try:
                stored_inputs = json.loads(stored_inputs)
            except json.JSONDecodeError:
                stored_inputs = None
        same_request = bool(
            reservation
            and reservation.get("parcel_reference") == reference
            and reservation.get("document_type") == type
            and stored_inputs == _jsonable(inputs)
        )
        if reservation and reservation["status"] == "ready" and same_request:
            return _archive_response(reservation)
        if reservation and reservation["status"] == "failed" and same_request:
            reservation = await db.fetchrow(
                """UPDATE parcel_document_archives
                   SET report_id = $1, status = 'pending', canonical_document_id = NULL,
                       snapshot = '{}'::jsonb, dataset_versions = '{}'::jsonb,
                       calculation_versions = '{}'::jsonb,
                       source_dates = '{}'::jsonb,
                       content_sha256 = NULL, storage_key = NULL, size_bytes = NULL,
                       renderer_version = $2, template_version = $3,
                       expires_at = CURRENT_TIMESTAMP + INTERVAL '30 days',
                       updated_at = CURRENT_TIMESTAMP
                   WHERE id = $4 AND owner_user_id = $5 AND status = 'failed'
                   RETURNING *""",
                report_id,
                _RENDERER_VERSION,
                _TEMPLATE_VERSION,
                int(reservation["id"]),
                user_id,
            )
        else:
            raise HTTPException(status_code=409, detail=_localized(locale, "This document request is already being processed or the idempotency key was reused", "Questa richiesta è già in elaborazione oppure la chiave di idempotenza è già stata usata per altri dati"))
        if reservation is None:
            raise HTTPException(status_code=409, detail=_localized(locale, "This document request is already being processed", "Questa richiesta è già in elaborazione"))

    storage_key: str | None = None
    try:
        from land_registry.routers import enrichment
        from land_registry.storage import upload_file

        parcel = await enrichment.get_parcel_by_reference(reference, id=body.feature_id)
        with parcel_dossier.collect_source_timings():
            if type == "fotovoltaico":
                gathered = await parcel_dossier.gather_inputs(reference, parcel, include_rooftop_pv=True)
            else:
                gathered = await parcel_dossier.gather_inputs(reference, parcel)
        if type == "stima-valore":
            quote_rows = ((gathered.get("omi_quotes") or {}).get("quotes") or [])
            requested_type = str(inputs.get("property_type") or "").strip().casefold()
            requested_zone = str(inputs.get("zone") or "").strip().casefold()
            requested_state = str(inputs.get("conservation_state") or "").strip().casefold()
            matching_quotes = [
                quote for quote in quote_rows
                if str(quote.get("cod_tipologia") or "").strip().casefold() == requested_type
                and str(quote.get("zona") or "").strip().casefold() == requested_zone
                and str(quote.get("stato_conservazione") or "").strip().casefold() == requested_state
            ]
            if len(matching_quotes) != 1:
                raise HTTPException(status_code=422, detail=_localized(locale, "The confirmed OMI quote does not match one unique published zone, type and condition row", "La quotazione OMI confermata non corrisponde a una sola riga pubblicata per zona, tipologia e stato"))
            quote = matching_quotes[0]
            surface = float(inputs["surface_sqm"])
            sale_min = float(quote["prezzo_min"]) * surface
            sale_max = float(quote["prezzo_max"]) * surface
            rent_min_raw = quote.get("locazione_min")
            rent_max_raw = quote.get("locazione_max")
            annual_rent = None if rent_min_raw is None or rent_max_raw is None else {
                "min_eur": float(rent_min_raw) * surface * 12,
                "max_eur": float(rent_max_raw) * surface * 12,
            }
            gathered["confirmed_valuation"] = {
                "surface_sqm": surface,
                "surface_basis": inputs["surface_basis"],
                "property_type": inputs["property_type"],
                "zone": quote.get("zona"),
                "conservation_state": quote.get("stato_conservazione"),
                "sale_min_eur": sale_min,
                "sale_max_eur": sale_max,
                "annual_rent": annual_rent,
                "rent_source_min_eur_sqm_month": rent_min_raw,
                "rent_source_max_eur_sqm_month": rent_max_raw,
                "accessory_areas_sqm": accessory_areas,
                "recorded_only": recorded_only,
                "confirmed": True,
            }
            gathered["selected_omi_quote"] = quote
        if type == "fotovoltaico":
            rooftop = gathered.get("building_rooftop") or {}
            rooftop_data = rooftop.get("data") if isinstance(rooftop.get("data"), dict) else {}
            buildings = rooftop_data.get("buildings") or []
            requested_building = str(inputs.get("building_id") or "")
            matching_buildings = [
                item for item in buildings
                if str(item.get("building_id") or item.get("id") or "") == requested_building
            ]
            if len(matching_buildings) != 1 or matching_buildings[0].get("available") is not True:
                raise HTTPException(status_code=422, detail=_localized(locale, "The selected OSM building has no available rooftop PV screening", "Lo screening fotovoltaico della copertura selezionata non è disponibile"))
            gathered["building_rooftop"] = {
                **rooftop,
                "data": {**rooftop_data, "buildings": matching_buildings},
            }
        gathered["document_inputs"] = inputs
        gathered["document_type"] = type
        variables, files = parcel_dossier.build_dossier(
            gathered,
            locale=locale,
            report_id=report_id,
            page_url=parcel_dossier.map_url(str(request.base_url), reference),
            document_type=type,
        )
        pdf = await parcel_dossier.render_dossier_pdf(variables, files)
        digest = hashlib.sha256(pdf).hexdigest()
        owner_folder = hashlib.sha256(user_id.encode()).hexdigest()[:24]
        stored = await upload_file(
            pdf,
            f"{report_id}.pdf",
            content_type="application/pdf",
            folder=f"parcel-documents/{owner_folder}",
            metadata={"report_id": report_id, "sha256": digest, "document_type": type},
        )
        if getattr(stored, "success", True) is False:
            raise RuntimeError("Storage adapter rejected the PDF")
        storage_key = (
            getattr(stored, "key", None)
            or getattr(stored, "storage_key", None)
            or getattr(getattr(stored, "file", None), "key", None)
            or getattr(getattr(stored, "file", None), "path", None)
        )
        if not storage_key:
            raise RuntimeError("Storage adapter did not return a file key")

        canonical_id = uuid4()
        version_id = uuid4()
        now = datetime.now(UTC)
        versions = {
            key: value
            for key, value in gathered.items()
            if key not in {"parcel", "neighbours"} and isinstance(value, dict)
        }
        dataset_versions = {
            key: value.get("dataset_version") or value.get("data_vintage")
            for key, value in versions.items()
            if value.get("dataset_version") or value.get("data_vintage")
        }
        source_dates = _snapshot_source_dates(versions)
        calculation_versions = _snapshot_calculation_versions(versions)
        props = (parcel.get("properties") or {}) if isinstance(parcel, dict) else {}
        snapshot = {
            "area_sqm": props.get("computed_area_sqm") or props.get("area_sqm"),
            "municipality": props.get("municipality_name") or props.get("municipality"),
            "reference": reference,
            "source_release": props.get("source_release"),
            "confirmed_valuation": gathered.get("confirmed_valuation"),
            "sections": _snapshot_document_sections(variables),
            "locale": variables.get("locale"),
        }
        async with db.get_connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO canonical_documents
                       (id, source_system, document_type, title, created_at, updated_at)
                       VALUES ($1, 'land_registry', 'parcel_report', $2, $3, $3)""",
                    canonical_id,
                    spec.title_en if locale == "en" else spec.title_it,
                    now,
                )
                await conn.execute(
                    """INSERT INTO canonical_document_versions
                       (id, document_id, version_number, content_hash, retrieved_at,
                        mime_type, raw_payload, created_at, updated_at)
                       VALUES ($1, $2, 1, $3, $4, 'application/pdf', $5::jsonb, $4, $4)""",
                    version_id,
                    canonical_id,
                    digest,
                    now,
                    json.dumps({
                        "report_id": report_id,
                        "renderer_version": _RENDERER_VERSION,
                        "template_version": _TEMPLATE_VERSION,
                        "dataset_versions": dataset_versions,
                        "calculation_versions": calculation_versions,
                        "source_dates": source_dates,
                        "validated_inputs": _jsonable(inputs),
                        "confirmed_valuation": _jsonable(gathered.get("confirmed_valuation")),
                    }),
                )
                try:
                    # The link is optional because some canonical imports do
                    # not contain this parcel. Isolate that lookup/write in a
                    # savepoint so a missing relation cannot abort the archive
                    # transaction which stores the generated document.
                    async with conn.transaction():
                        parcel_row = await conn.fetchrow(
                            """SELECT id FROM canonical_cadastral_parcels
                               WHERE national_reference = $1
                               ORDER BY created_at DESC LIMIT 1""",
                            reference,
                        )
                        if parcel_row is not None:
                            await conn.execute(
                                """INSERT INTO canonical_document_links
                                   (id, document_id, entity_type, entity_id, relation_type, created_at, updated_at)
                                   VALUES ($1, $2, 'parcel', $3, 'generated_report', $4, $4)""",
                                uuid4(), canonical_id, parcel_row["id"], now,
                            )
                except Exception:
                    # The app archive still owns the stable parcel reference;
                    # some canonical imports may not yet include this parcel.
                    log.info("Canonical parcel link not created for generated report %s", report_id)
                row = await conn.fetchrow(
                    """UPDATE parcel_document_archives
                       SET canonical_document_id = $1, snapshot = $2::jsonb,
                           dataset_versions = $3::jsonb,
                           calculation_versions = $4::jsonb,
                           source_dates = $5::jsonb,
                           content_sha256 = $6, storage_key = $7, size_bytes = $8,
                           status = 'ready', expires_at = CURRENT_TIMESTAMP + INTERVAL '30 days',
                           updated_at = CURRENT_TIMESTAMP
                       WHERE id = $9 AND owner_user_id = $10
                         AND delete_requested IS FALSE
                         AND expires_at > CURRENT_TIMESTAMP
                       RETURNING *""",
                    canonical_id,
                    json.dumps(_jsonable(snapshot)),
                    json.dumps(_jsonable(dataset_versions)),
                    json.dumps(_jsonable(calculation_versions)),
                    json.dumps(_jsonable(source_dates)),
                    digest,
                    str(storage_key),
                    len(pdf),
                    int(reservation["id"]),
                    user_id,
                )
                if row is None:
                    raise RuntimeError("Archive reservation expired before document publication")
        return _archive_response(row)
    except HTTPException:
        await db.execute(
            "UPDATE parcel_document_archives SET status = 'failed', updated_at = CURRENT_TIMESTAMP WHERE id = $1 AND owner_user_id = $2",
            int(reservation["id"]), user_id,
        )
        raise
    except Exception as exc:  # noqa: BLE001 - keep provider/storage detail out of API responses
        if storage_key:
            try:
                from land_registry.storage import delete_file

                await delete_file(storage_key)
            except Exception:
                log.warning("Could not clean up failed parcel document object", exc_info=True)
        await db.execute(
            "UPDATE parcel_document_archives SET status = 'failed', updated_at = CURRENT_TIMESTAMP WHERE id = $1 AND owner_user_id = $2",
            int(reservation["id"]), user_id,
        )
        log.warning("Parcel document generation failed for %s (%s)", reference, exc.__class__.__name__)
        raise HTTPException(status_code=503, detail=_localized(locale, "The parcel document could not be generated", "Non è stato possibile generare il documento della particella")) from exc


@router.get("/documents", responses={401: {"description": "Authentication required"}})
async def list_documents(
    parcel_reference: str | None = Query(default=None, max_length=512),
    user=Depends(get_current_user),
):
    user_id = str(user.id)
    db = _db()
    from land_registry.parcel_retention import purge_expired_document_archives

    await purge_expired_document_archives(owner_user_id=user_id)
    rows = await db.fetch(
        """SELECT * FROM parcel_document_archives
           WHERE owner_user_id = $1 AND status = 'ready'
             AND delete_requested IS FALSE
             AND expires_at > CURRENT_TIMESTAMP
             AND ($2::text IS NULL OR parcel_reference = $2)
           ORDER BY created_at DESC, id DESC LIMIT 200""",
        user_id,
        parcel_reference,
    )
    return {"items": [_archive_response(row) for row in rows]}


@router.get("/documents/{id}/pdf", responses={401: {"description": "Authentication required"}, 404: {"description": "Document not found"}})
async def download_document(id: int, user=Depends(get_current_user)):
    row = await _owned_archive_row(id, str(user.id))
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    try:
        from land_registry.storage import download_file

        content = await download_file(str(row["storage_key"]))
    except Exception as exc:  # noqa: BLE001
        log.warning("Archived parcel PDF is unavailable: %s", id, exc_info=True)
        raise HTTPException(status_code=503, detail="The archived PDF is temporarily unavailable") from exc
    filename = re.sub(r"[^A-Za-z0-9._-]+", "-", str(row["report_id"])) + ".pdf"
    return Response(content, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/documents/{id}/export", responses={401: {"description": "Authentication required"}, 404: {"description": "Document not found"}})
async def export_document(id: int, user=Depends(get_current_user)):
    """Download the archived PDF and its provenance manifest as one ZIP."""
    row = await _owned_archive_row(id, str(user.id))
    if not row:
        raise HTTPException(status_code=404, detail="Document not found")
    try:
        from land_registry.storage import download_file

        pdf = await download_file(str(row["storage_key"]))
    except Exception as exc:  # noqa: BLE001
        log.warning("Archived parcel PDF is unavailable: %s", id, exc_info=True)
        raise HTTPException(status_code=503, detail="The archived PDF is temporarily unavailable") from exc

    safe_report_id = re.sub(r"[^A-Za-z0-9._-]+", "-", str(row["report_id"]))
    manifest = json.dumps(_export_manifest(row), ensure_ascii=False, indent=2).encode("utf-8")
    output = io.BytesIO()
    with zipfile.ZipFile(output, mode="w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(f"{safe_report_id}.pdf", pdf)
        archive.writestr("manifest.json", manifest)
    return Response(
        content=output.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{safe_report_id}-export.zip"'},
    )


@router.delete("/documents/{id}", responses={401: {"description": "Authentication required"}, 404: {"description": "Document not found"}})
async def delete_document(id: int, user=Depends(get_current_user)):
    db = _db()
    owner_user_id = str(user.id)
    async with db.get_connection() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                """SELECT * FROM parcel_document_archives
                   WHERE id = $1 AND owner_user_id = $2 AND status = 'ready'
                   FOR UPDATE""",
                id,
                owner_user_id,
            )
            if row is None:
                raise HTTPException(status_code=404, detail="Document not found")
            await conn.execute(
                """UPDATE parcel_document_archives SET delete_requested = TRUE,
                          updated_at = CURRENT_TIMESTAMP
                   WHERE id = $1 AND owner_user_id = $2""",
                id,
                owner_user_id,
            )

    try:
        from land_registry.storage import delete_file, file_exists

        key = str(row["storage_key"])
        if await file_exists(key):
            deleted = await delete_file(key)
            if deleted is False and await file_exists(key):
                raise RuntimeError("Storage adapter did not delete the archived PDF")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="The archived PDF could not be deleted") from exc
    canonical_id = row["canonical_document_id"]
    async with db.get_connection() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM parcel_document_archives WHERE id = $1 AND owner_user_id = $2", id, owner_user_id)
            if canonical_id:
                await conn.execute("DELETE FROM canonical_document_links WHERE document_id = $1", canonical_id)
                await conn.execute("DELETE FROM canonical_document_versions WHERE document_id = $1", canonical_id)
                await conn.execute("DELETE FROM canonical_documents WHERE id = $1", canonical_id)
    return {"success": True, "id": id}


__all__ = ["DocumentGenerationRequest", "router"]
